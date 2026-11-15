"""Database layer tests on a small synthetic claims file (no network, no big DB)."""

import csv
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from distributed_insurance.db.database import connect, load_claims_csv  # noqa: E402
from distributed_insurance.db.distributions import get_segment, list_segments  # noqa: E402
from distributed_insurance.db.store import save_term  # noqa: E402
from distributed_insurance.simulation.montecarlo import (  # noqa: E402
    PoolParams, run_simulation, summarize,
)
from distributed_insurance.simulation.report_example import run  # noqa: E402

COLS = ["id", "state", "yearOfLoss", "dateOfLoss", "ratedFloodZone", "elevatedBuildingIndicator",
        "originalConstructionDate", "amountPaidOnBuildingClaim", "amountPaidOnContentsClaim",
        "totalBuildingInsuranceCoverage", "floodEvent", "latitude", "longitude", "countyCode"]


@pytest.fixture
def con(tmp_path):
    rows, i = [], 0
    zones = ["AE", "VE", "A07", "X", "B", "C", "D", ""]
    for zone in zones:
        for elevated in ("True", "False"):
            for built in ("1960-01-01", "1990-01-01"):
                for k in range(5):
                    i += 1
                    rows.append([i, "FL", 2000 + k, f"{2000 + k}-09-01", zone, elevated, built,
                                 1000 * (k + 1), 0, 250000, "Test Storm", 27.0, -82.0, 12057])
    rows.append([i + 1, "FL", 2001, "2001-09-01", "AE", "False", "1990-01-01", 0, 0, 1, "", 0, 0, 0])
    path = tmp_path / "claims.csv"
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        w.writerows(rows)
    c = connect(tmp_path / "test.duckdb")
    assert load_claims_csv(c, path, state="FL") == len(rows)
    yield c
    c.close()


def test_eight_segments_and_zone_mapping(con):
    segs = list_segments(con)
    assert len(segs) == 8
    probs = {s.zone_group: s.annual_claim_prob for s in segs}
    assert probs == {"100-year": 0.01, "500-year": 0.002}
    # A/V zones: 3 zones x 5 claims per cell; X/B/C: 3 x 5. D, blank and $0 claims excluded.
    assert all(s.n_claims == 15 for s in segs)
    assert all(s.mean_severity == 3000 for s in segs)


def test_segment_lookup(con):
    assert get_segment(con, "500-year / elevated / pre").pre_1975 is True
    with pytest.raises(ValueError):
        get_segment(con, "100-year")


def test_save_term_roundtrip(con):
    platform, _ = run(verbose=False)
    tid = save_term(con, platform, label="fig1")
    nets = dict(con.execute(
        "SELECT address, net FROM platform_net_positions WHERE term_id = ?", [tid]).fetchall())
    assert float(nets["platform-owner"]) == -15 and float(nets["D"]) == 11
    assert con.execute("SELECT count(*) FROM platform_trades WHERE term_id = ?", [tid]).fetchone()[0] == 1
    assert con.execute("SELECT investor_loss FROM platform_settlements WHERE term_id = ?",
                       [tid]).fetchone()[0] == 25


def test_simulation_stores_runs(con):
    rid = run_simulation(con, "100-year / not elevated / post", n_terms=5,
                         params=PoolParams(n_policies=200, presims=2000), seed=3, persist_terms=True)
    df = summarize(con, [rid])
    assert len(df) == 1 and int(df.n_terms[0]) == 5
    assert con.execute("SELECT count(*) FROM sim_terms WHERE run_id = ?", [rid]).fetchone()[0] == 5
    assert con.execute("SELECT count(*) FROM platform_terms").fetchone()[0] == 5
    # every simulated claim points at a real claim row
    orphans = con.execute("""
        SELECT count(*) FROM platform_claims c LEFT JOIN nfip_claims n ON n.id = c.source_claim_id
        WHERE n.id IS NULL""").fetchone()[0]
    assert orphans == 0
