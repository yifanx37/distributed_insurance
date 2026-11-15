"""Save a platform term (and everything that happened in it) to DuckDB."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional

import duckdb
import pandas as pd

from ..application.insurance_platform import InsurancePlatform


def _json_default(o):
    if isinstance(o, Decimal):
        return str(o)
    return str(o)


def _insert(con: duckdb.DuckDBPyConnection, table: str, rows: List[dict]) -> None:
    if not rows:
        return
    df = pd.DataFrame(rows)
    con.register("_rows", df)
    cols = ", ".join(df.columns)
    con.execute(f"INSERT INTO {table} ({cols}) SELECT {cols} FROM _rows")
    con.unregister("_rows")


def save_term(con: duckdb.DuckDBPyConnection, platform: InsurancePlatform,
              label: str = "", segment: Optional[str] = None,
              source_claim_ids: Optional[Dict[str, int]] = None) -> int:
    """Write the platform's full state to the platform_* tables. Returns term_id."""
    term_id = con.execute("SELECT nextval('term_seq')").fetchone()[0]
    p = platform
    con.execute(
        "INSERT INTO platform_terms VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [term_id, label, segment, datetime.now(timezone.utc).replace(tzinfo=None),
         p.premium, p.benefit, p.phase.value, p.premiums_collected,
         p.capital_collected, p.interest_committed, p.reserve],
    )
    _insert(con, "platform_tokens", [
        dict(term_id=term_id, token_id=t.token_id, interest_rate=float(t.interest_rate),
             max_loss=float(t.max_loss), amount_per_stake=float(t.amount_per_stake),
             stakes_outstanding=t.total_supply)
        for t in p.tokens.values()
    ])
    _insert(con, "platform_policyholders", [
        dict(term_id=term_id, address=a, username_hash=h, premium_paid=float(p.premium))
        for a, h in p._policyholders.items()
    ])
    _insert(con, "platform_positions", [
        dict(term_id=term_id, address=a, token_id=tid, stakes=n)
        for tid, t in p.tokens.items() for a, n in t.holders().items()
    ])
    src = source_claim_ids or {}
    _insert(con, "platform_claims", [
        dict(term_id=term_id, claim_id=c.claim_id, policyholder=c.policyholder,
             status=c.status.value, amount_claimed=float(c.amount_claimed),
             benefit_paid=float(c.benefit_paid), source_claim_id=src.get(c.policyholder))
        for c in p.claims
    ])
    _insert(con, "platform_trades", [
        dict(term_id=term_id, trade_id=t.trade_id, token_id=t.token_id, seller=t.seller,
             buyer=t.buyer, stakes=t.stakes, price=float(t.price), status=t.status.value)
        for t in p.trades.all_trades()
    ])
    _insert(con, "platform_events", [
        dict(term_id=term_id, seq=i, event=e.name, data=json.dumps(e.data, default=_json_default))
        for i, e in enumerate(p.events, 1)
    ])
    if p.settlement is not None:
        s, plan = p.settlement, p.settlement.plan
        con.execute(
            "INSERT INTO platform_settlements VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [term_id, plan.premiums, plan.benefits_due, plan.interest_due, plan.shortfall,
             plan.investor_loss, plan.platform_cover, plan.platform_surplus,
             s.reserve_used, s.returned_to_owner, s.benefit_scale],
        )
    _insert(con, "platform_net_positions", [
        dict(term_id=term_id, address=a, net=float(v),
             role="owner" if a == p.owner else
                  "investor" if p.is_investor(a) else
                  "policyholder" if p.is_policyholder(a) else "other")
        for a, v in p.net_positions().items()
    ])
    return term_id
