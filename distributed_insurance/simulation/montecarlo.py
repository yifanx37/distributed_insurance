"""Monte Carlo simulation of the platform on real NFIP claim distributions.

For one of the report's 8 segments:

1. **Price the pool.** Expected loss per policy = annual claim probability ×
   mean claim (capped at the policy limit). A quick pre-simulation of the
   pool's aggregate yearly loss gives the loss at the chosen confidence level
   (e.g. the 1-in-100-year loss). Investor capital is sized so premiums plus the
   investors' maximum losses cover that extreme loss (report §4: "the capital
   needed to cover extreme cases"). Premiums cover expected loss + a load +
   the interest promised to investors.
2. **Run terms.** Each term is a full run of ``InsurancePlatform``:
   policyholders sign up, investors buy two tokens (low-risk and high-risk),
   each policyholder floods with the segment's probability, and claim amounts
   are drawn from the segment's real claim payments. The platform then settles.
3. **Store results** in ``sim_runs`` / ``sim_terms`` (and optionally every term's
   full records in the ``platform_*`` tables).
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

import duckdb
import numpy as np
import pandas as pd

from ..db.distributions import Segment, get_segment, severity_with_ids
from ..db.store import _insert, save_term
from ..application.insurance_platform import InsurancePlatform
from ..core.ledger import StablecoinLedger


@dataclass
class PoolParams:
    n_policies: int = 1000
    benefit_limit: float = 250_000          # NFIP residential building maximum
    premium_load: float = 0.20              # margin over expected loss
    confidence: float = 0.99                # capital covers the 1-in-100 term
    low_rate: float = 0.03
    low_max_loss: float = 0.10
    high_rate: float = 0.10
    high_max_loss: float = 0.50
    high_share: float = 0.30                # share of capital in the high-risk token
    stake_size: float = 1_000
    n_investors: int = 10
    presims: int = 20_000


@dataclass
class PoolPricing:
    segment: str
    claim_prob: float
    mean_capped_claim: float
    expected_loss_per_policy: float
    tail_loss: float                        # aggregate loss at the confidence level
    low_stakes: int
    high_stakes: int
    capital: float
    interest: float
    premium: float


def _aggregate_losses(rng, n_policies, p, sev, n_terms):
    counts = rng.binomial(n_policies, p, size=n_terms)
    draws = rng.choice(sev, size=int(counts.sum()))
    term_idx = np.repeat(np.arange(n_terms), counts)
    return np.bincount(term_idx, weights=draws, minlength=n_terms)


def price_pool(segment: Segment, sev: np.ndarray, params: PoolParams,
               rng: np.random.Generator) -> PoolPricing:
    capped = np.minimum(sev, params.benefit_limit)
    p = segment.annual_claim_prob
    el_policy = p * capped.mean()
    el_total = el_policy * params.n_policies
    tail = float(np.quantile(_aggregate_losses(rng, params.n_policies, p, capped, params.presims),
                             params.confidence))

    w_hi = params.high_share
    capacity_per_dollar = (1 - w_hi) * params.low_max_loss + w_hi * params.high_max_loss
    capital_needed = max(tail - el_total * (1 + params.premium_load), 0) / capacity_per_dollar
    low_stakes = max(1, math.ceil(capital_needed * (1 - w_hi) / params.stake_size))
    high_stakes = max(1, math.ceil(capital_needed * w_hi / params.stake_size))
    capital = (low_stakes + high_stakes) * params.stake_size
    interest = params.stake_size * (low_stakes * params.low_rate + high_stakes * params.high_rate)
    premium = math.ceil((el_total * (1 + params.premium_load) + interest) / params.n_policies * 100) / 100
    return PoolPricing(segment.segment, p, float(capped.mean()), el_policy, tail,
                       low_stakes, high_stakes, capital, interest, premium)


def _split(total: int, parts: int):
    base, extra = divmod(total, parts)
    return [base + (1 if i < extra else 0) for i in range(parts)]


def run_term(pricing: PoolPricing, params: PoolParams, rng: np.random.Generator,
             claim_ids: np.ndarray, claim_amounts: np.ndarray):
    """Run one full platform term. Returns (platform, report, source_claim_ids)."""
    usdt = StablecoinLedger()
    owner = "platform-owner"
    plat = InsurancePlatform(usdt, owner, premium=Decimal(str(pricing.premium)),
                             benefit=Decimal(str(params.benefit_limit)))
    reserve = Decimal(str(params.n_policies * params.benefit_limit))
    usdt.mint(owner, reserve)
    usdt.approve(owner, plat.address, reserve)

    plat.add_token(owner, "LOW-RISK", str(params.low_rate), str(params.low_max_loss), params.stake_size)
    plat.add_token(owner, "HIGH-RISK", str(params.high_rate), str(params.high_max_loss), params.stake_size)
    plat.fund_reserve(owner, reserve)

    plat.open_policyholder_signup(owner)
    holders = [f"PH-{i:05d}" for i in range(params.n_policies)]
    for h in holders:
        usdt.mint(h, plat.premium)
        usdt.approve(h, plat.address, plat.premium)
        plat.create_participant(h, h)

    plat.open_investor_signup(owner)
    n_hi = max(1, round(params.n_investors * params.high_share))
    n_lo = max(1, params.n_investors - n_hi)
    allocations = (
        [("LOW-RISK", f"INV-L{i:02d}", s) for i, s in enumerate(_split(pricing.low_stakes, n_lo)) if s]
        + [("HIGH-RISK", f"INV-H{i:02d}", s) for i, s in enumerate(_split(pricing.high_stakes, n_hi)) if s]
    )
    for token, inv, stakes in allocations:
        amt = Decimal(str(stakes * params.stake_size))
        usdt.mint(inv, amt)
        usdt.approve(inv, plat.address, amt)
        plat.create_investor(inv, token, amt, inv)

    plat.start_term(owner)
    flooded = np.flatnonzero(rng.random(params.n_policies) < pricing.claim_prob)
    picks = rng.integers(0, claim_amounts.size, size=flooded.size)
    source = {}
    for idx, pick in zip(flooded, picks):
        h = holders[idx]
        plat.file_claim(h, {"source": "NFIP", "nfip_claim_id": int(claim_ids[pick])},
                        amount=Decimal(str(round(claim_amounts[pick], 2))))
        source[h] = int(claim_ids[pick])

    report = plat.settle(owner)
    return plat, report, source


def _token_returns(plat: InsurancePlatform, report):
    plan = plat.settlement.plan
    out = {}
    risks = {tid: t.total_supply * t.risk_per_stake for tid, t in plat.tokens.items()}
    total_risk = sum(risks.values())
    for tid, t in plat.tokens.items():
        capital = t.total_supply * t.amount_per_stake
        if capital == 0:
            out[tid] = None
            continue
        loss = plan.investor_loss * risks[tid] / total_risk if total_risk else 0
        out[tid] = float((capital * t.interest_rate - loss) / capital)
    return out


def run_simulation(con: duckdb.DuckDBPyConnection, segment_name: str, n_terms: int = 200,
                   params: Optional[PoolParams] = None, seed: Optional[int] = None,
                   persist_terms: bool = False, progress: bool = False) -> int:
    """Simulate ``n_terms`` terms for one segment. Returns the run_id."""
    params = params or PoolParams()
    rng = np.random.default_rng(seed)
    seg = get_segment(con, segment_name)
    ids, amounts = severity_with_ids(con, seg)
    pricing = price_pool(seg, amounts, params, rng)

    run_id = con.execute("SELECT nextval('sim_seq')").fetchone()[0]
    con.execute("INSERT INTO sim_runs VALUES (?,?,?,?,?,?,?,?)", [
        run_id, datetime.now(timezone.utc).replace(tzinfo=None), seg.segment, n_terms,
        params.n_policies, params.benefit_limit, pricing.premium,
        json.dumps({"params": asdict(params), "pricing": asdict(pricing), "seed": seed}),
    ])

    rows = []
    for k in range(1, n_terms + 1):
        plat, report, source = run_term(pricing, params, rng, ids, amounts)
        plan = report.plan
        r = _token_returns(plat, report)
        rows.append(dict(
            run_id=run_id, term_no=k,
            n_claims=sum(1 for c in plat.claims),
            benefits_paid=float(sum(report.benefits_paid.values())),
            investor_loss=float(plan.investor_loss),
            platform_cover=float(plan.platform_cover),
            platform_net=float(plat.net_positions()[plat.owner]),
            low_risk_return=r["LOW-RISK"], high_risk_return=r["HIGH-RISK"],
            max_loss_breached=plan.platform_cover > 0,
        ))
        if persist_terms:
            save_term(con, plat, label=f"sim run {run_id} term {k}", segment=seg.segment,
                      source_claim_ids=source)
        if progress and k % max(1, n_terms // 10) == 0:
            print(f"  {seg.segment}: {k}/{n_terms} terms")
    _insert(con, "sim_terms", rows)
    return run_id


def summarize(con: duckdb.DuckDBPyConnection, run_ids=None) -> pd.DataFrame:
    where = ""
    if run_ids:
        where = "WHERE r.run_id IN (" + ",".join(str(int(i)) for i in run_ids) + ")"
    return con.execute(f"""
        SELECT r.run_id, r.segment, r.n_terms, r.n_policies,
               r.premium                                            AS premium_per_policy,
               CAST(json_extract(r.params, '$.pricing.capital') AS DOUBLE) AS investor_capital,
               avg(t.n_claims)                                      AS avg_claims,
               avg(t.benefits_paid)                                 AS avg_benefits,
               avg(t.low_risk_return)                               AS low_risk_mean_return,
               min(t.low_risk_return)                               AS low_risk_worst,
               avg(t.high_risk_return)                              AS high_risk_mean_return,
               min(t.high_risk_return)                              AS high_risk_worst,
               avg(CASE WHEN t.investor_loss > 0 THEN 1 ELSE 0 END) AS p_investor_loss,
               avg(CASE WHEN t.max_loss_breached THEN 1 ELSE 0 END) AS p_platform_covers,
               avg(t.platform_net)                                  AS platform_mean_net,
               quantile_cont(t.platform_net, 0.01)                  AS platform_net_p01
        FROM sim_runs r JOIN sim_terms t USING (run_id)
        {where}
        GROUP BY ALL ORDER BY r.run_id
    """).df()
