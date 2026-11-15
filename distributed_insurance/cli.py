"""Command line: ``python -m distributed_insurance <command>`` (or ``nfip-insurance``).

Commands
  segments                     the report's 8 claim distributions, from the database
  example [--save]             the report's Figure 1 example (optionally saved to the DB)
  simulate --segment S | --all Monte Carlo on real claim distributions, stored in the DB
  results [RUN_ID ...]         summary of stored simulation runs
  sql "SELECT ..."             run any query against the database
  build-db --csv FILE          (re)load claims from a CSV
  build-db --download --state FL   refresh claims straight from FEMA's OpenFEMA API
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from typing import List, Optional

import pandas as pd

from .db.database import DEFAULT_DB, connect, has_table, load_claims_csv

pd.set_option("display.width", 250)
pd.set_option("display.max_columns", 40)
pd.set_option("display.max_colwidth", 45)


def _require_claims(con) -> None:
    if not has_table(con, "nfip_claims"):
        sys.exit("No claims in the database yet. Run: build-db --csv FILE  or  build-db --download --state FL")


def cmd_segments(con, a) -> None:
    _require_claims(con)
    df = con.execute("""
        SELECT segment, n_claims, annual_claim_prob AS prob, est_properties_per_year AS est_props,
               round(mean_severity) AS mean, round(p50) AS p50, round(p90) AS p90,
               round(p95) AS p95, round(p99) AS p99, round(expected_annual_loss, 2) AS exp_annual_loss
        FROM segment_stats
    """).df()
    print(df.to_string(index=False))


def cmd_example(con, a) -> None:
    from .simulation.report_example import run
    platform, _ = run(a_files_claim=not a.no_claim, verbose=True)
    if a.save:
        from .db.store import save_term
        tid = save_term(con, platform, label="Report Figure 1 example")
        print(f"\nsaved as term_id {tid} (see platform_* tables)")


def cmd_simulate(con, a) -> None:
    from .db.distributions import list_segments
    from .simulation.montecarlo import PoolParams, run_simulation, summarize
    _require_claims(con)
    params = PoolParams(
        n_policies=a.policies, benefit_limit=a.limit, premium_load=a.load,
        confidence=a.confidence, low_rate=a.low_rate, low_max_loss=a.low_max_loss,
        high_rate=a.high_rate, high_max_loss=a.high_max_loss, high_share=a.high_share,
        n_investors=a.investors,
    )
    names = [s.segment for s in list_segments(con)] if a.all else [a.segment]
    run_ids = []
    for i, name in enumerate(names):
        seed = None if a.seed is None else a.seed + i
        rid = run_simulation(con, name, a.terms, params, seed, persist_terms=a.persist, progress=True)
        run_ids.append(rid)
    _print_results(con, run_ids)


def _print_results(con, run_ids: Optional[List[int]]) -> None:
    from .simulation.montecarlo import summarize
    df = summarize(con, run_ids)
    if df.empty:
        print("no simulation runs stored yet")
        return
    show = pd.DataFrame({
        "run": df.run_id, "segment": df.segment, "terms": df.n_terms,
        "premium": df.premium_per_policy.map(lambda v: f"{float(v):,.2f}"),
        "capital": df.investor_capital.map(lambda v: f"{v:,.0f}"),
        "claims/term": df.avg_claims.round(1),
        "low-risk ret": df.low_risk_mean_return.map(lambda v: f"{v:.2%}"),
        "low worst": df.low_risk_worst.map(lambda v: f"{v:.2%}"),
        "high-risk ret": df.high_risk_mean_return.map(lambda v: f"{v:.2%}"),
        "high worst": df.high_risk_worst.map(lambda v: f"{v:.2%}"),
        "P(inv loss)": df.p_investor_loss.map(lambda v: f"{v:.1%}"),
        "P(platform covers)": df.p_platform_covers.map(lambda v: f"{v:.1%}"),
        "platform avg net": df.platform_mean_net.map(lambda v: f"{v:,.0f}"),
    })
    print(show.to_string(index=False))


def cmd_results(con, a) -> None:
    _print_results(con, a.run_ids or None)


def cmd_sql(con, a) -> None:
    print(con.execute(a.query).df().to_string(index=False))


def cmd_build_db(con, a) -> None:
    if a.download:
        from .data.openfema import download_csv
        tmp = os.path.join(tempfile.gettempdir(), f"nfip_claims_{a.state or 'ALL'}.csv")
        if os.path.exists(tmp):
            os.remove(tmp)
        download_csv(tmp, state=a.state)
        csv_path = tmp
    elif a.csv:
        csv_path = a.csv
    else:
        sys.exit("build-db needs --csv FILE or --download")
    n = load_claims_csv(con, csv_path, state=a.state)
    print(f"loaded {n:,} claims into {a.db}")


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(prog="distributed_insurance", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(DEFAULT_DB), help=f"DuckDB file (default {DEFAULT_DB})")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("segments").set_defaults(fn=cmd_segments)

    p = sub.add_parser("example")
    p.add_argument("--save", action="store_true", help="store the term in the database")
    p.add_argument("--no-claim", action="store_true", help="run the no-claim variant")
    p.set_defaults(fn=cmd_example)

    p = sub.add_parser("simulate")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--segment", help="segment name or fragment, e.g. '100-year / not elevated / post'")
    g.add_argument("--all", action="store_true", help="all 8 segments")
    p.add_argument("--terms", type=int, default=200)
    p.add_argument("--policies", type=int, default=1000)
    p.add_argument("--limit", type=float, default=250_000, help="benefit limit per policy")
    p.add_argument("--load", type=float, default=0.20, help="premium load over expected loss")
    p.add_argument("--confidence", type=float, default=0.99, help="tail level capital must cover")
    p.add_argument("--low-rate", type=float, default=0.03)
    p.add_argument("--low-max-loss", type=float, default=0.10)
    p.add_argument("--high-rate", type=float, default=0.10)
    p.add_argument("--high-max-loss", type=float, default=0.50)
    p.add_argument("--high-share", type=float, default=0.30)
    p.add_argument("--investors", type=int, default=10)
    p.add_argument("--seed", type=int)
    p.add_argument("--persist", action="store_true",
                   help="also store every term's full records in platform_* tables")
    p.set_defaults(fn=cmd_simulate)

    p = sub.add_parser("results")
    p.add_argument("run_ids", nargs="*", type=int)
    p.set_defaults(fn=cmd_results)

    p = sub.add_parser("sql")
    p.add_argument("query")
    p.set_defaults(fn=cmd_sql)

    p = sub.add_parser("build-db")
    p.add_argument("--csv")
    p.add_argument("--download", action="store_true")
    p.add_argument("--state", help="two-letter state code (with --download)")
    p.set_defaults(fn=cmd_build_db)

    a = ap.parse_args(argv)
    con = connect(a.db, read_only=a.cmd in ("segments", "results", "sql") and os.path.exists(a.db))
    try:
        a.fn(con, a)
    finally:
        con.close()


if __name__ == "__main__":
    main()
