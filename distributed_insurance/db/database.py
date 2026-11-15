"""DuckDB database: claims data, risk segments and platform records in one file.

Tables / views
--------------
nfip_claims          raw OpenFEMA "NFIP Redacted Claims" rows (typed, one row per claim)
claims_modeled       view: claims with a building payment, tagged with the report's 3 factors
segment_stats        view: the report's 8 distributions (frequency + severity percentiles)
platform_*           records written by ``PlatformStore`` (terms, tokens, claims, trades, ...)
sim_*                Monte Carlo runs written by ``simulation.montecarlo``
data_loads           provenance of every claims load
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union

import duckdb

DEFAULT_DB = Path(os.environ.get(
    "NFIP_DB", Path(__file__).resolve().parents[2] / "data" / "nfip.duckdb"))

# Report §3.3: X = 500-year floodplain (0.2%/yr); AE and VE = 100-year floodplain (1%/yr).
# B and C are the pre-1985 names for what is now shaded/unshaded X; A* and V* variants
# (A, AH, AO, A01-A30, V01-V30, ...) are all 100-year zones. D and blank are unrated.
ZONE_SQL = """
    CASE
        WHEN ratedFloodZone IS NULL OR ratedFloodZone = '' OR ratedFloodZone LIKE 'D%' THEN NULL
        WHEN ratedFloodZone LIKE 'V%' OR ratedFloodZone LIKE 'A%' THEN '100-year'
        WHEN ratedFloodZone LIKE 'X%' OR ratedFloodZone LIKE 'B%' OR ratedFloodZone LIKE 'C%' THEN '500-year'
        ELSE NULL
    END
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS data_loads (
    loaded_at TIMESTAMP, source VARCHAR, state VARCHAR, row_count BIGINT
);

CREATE OR REPLACE VIEW claims_modeled AS
SELECT
    id,
    yearOfLoss                                        AS year_of_loss,
    dateOfLoss                                        AS date_of_loss,
    ratedFloodZone                                    AS rated_flood_zone,
    {ZONE_SQL}                                        AS zone_group,
    CAST(CASE WHEN ({ZONE_SQL}) = '100-year' THEN 0.01 ELSE 0.002 END AS DOUBLE) AS annual_flood_prob,
    COALESCE(elevatedBuildingIndicator, FALSE)        AS elevated,
    year(originalConstructionDate) < 1975             AS pre_1975,
    amountPaidOnBuildingClaim                         AS building_paid,
    amountPaidOnContentsClaim                         AS contents_paid,
    totalBuildingInsuranceCoverage                    AS building_coverage,
    floodEvent                                        AS flood_event,
    latitude, longitude, countyCode                   AS county_code
FROM nfip_claims
WHERE amountPaidOnBuildingClaim > 0
  AND originalConstructionDate IS NOT NULL
  AND ({ZONE_SQL}) IS NOT NULL;

-- The report's 8 distributions: zone group x elevated x pre/post-1975.
CREATE OR REPLACE VIEW segment_stats AS
WITH yrs AS (SELECT max(year_of_loss) - min(year_of_loss) + 1 AS n_years FROM claims_modeled)
SELECT
    zone_group || ' / ' || CASE WHEN elevated THEN 'elevated' ELSE 'not elevated' END
               || ' / ' || CASE WHEN pre_1975 THEN 'pre-1975' ELSE 'post-1975' END AS segment,
    zone_group, elevated, pre_1975,
    any_value(annual_flood_prob)                       AS annual_claim_prob,
    count(*)                                           AS n_claims,
    -- Report §3.3: claims / flood probability approximates the number of insured properties
    round(count(*) / any_value(yrs.n_years) / any_value(annual_flood_prob)) AS est_properties_per_year,
    avg(building_paid)                                 AS mean_severity,
    stddev_samp(building_paid)                         AS sd_severity,
    quantile_cont(building_paid, 0.10)                 AS p10,
    quantile_cont(building_paid, 0.25)                 AS p25,
    quantile_cont(building_paid, 0.50)                 AS p50,
    quantile_cont(building_paid, 0.75)                 AS p75,
    quantile_cont(building_paid, 0.90)                 AS p90,
    quantile_cont(building_paid, 0.95)                 AS p95,
    quantile_cont(building_paid, 0.99)                 AS p99,
    max(building_paid)                                 AS max_severity,
    any_value(annual_flood_prob) * avg(building_paid)  AS expected_annual_loss
FROM claims_modeled, yrs
GROUP BY zone_group, elevated, pre_1975
ORDER BY zone_group, elevated, pre_1975;

-- Platform records ------------------------------------------------------------
CREATE SEQUENCE IF NOT EXISTS term_seq START 1;
CREATE TABLE IF NOT EXISTS platform_terms (
    term_id BIGINT PRIMARY KEY, label VARCHAR, segment VARCHAR, created_at TIMESTAMP,
    premium DECIMAL(18,2), benefit_limit DECIMAL(18,2), phase VARCHAR,
    premiums_collected DECIMAL(18,2), capital_collected DECIMAL(18,2),
    interest_committed DECIMAL(18,2), reserve DECIMAL(18,2)
);
CREATE TABLE IF NOT EXISTS platform_tokens (
    term_id BIGINT, token_id VARCHAR, interest_rate DECIMAL(9,6), max_loss DECIMAL(9,6),
    amount_per_stake DECIMAL(18,2), stakes_outstanding BIGINT
);
CREATE TABLE IF NOT EXISTS platform_policyholders (
    term_id BIGINT, address VARCHAR, username_hash VARCHAR, premium_paid DECIMAL(18,2)
);
CREATE TABLE IF NOT EXISTS platform_positions (
    term_id BIGINT, address VARCHAR, token_id VARCHAR, stakes BIGINT
);
CREATE TABLE IF NOT EXISTS platform_claims (
    term_id BIGINT, claim_id BIGINT, policyholder VARCHAR, status VARCHAR,
    amount_claimed DECIMAL(18,2), benefit_paid DECIMAL(18,2), source_claim_id BIGINT
);
CREATE TABLE IF NOT EXISTS platform_trades (
    term_id BIGINT, trade_id BIGINT, token_id VARCHAR, seller VARCHAR, buyer VARCHAR,
    stakes BIGINT, price DECIMAL(18,2), status VARCHAR
);
CREATE TABLE IF NOT EXISTS platform_events (
    term_id BIGINT, seq BIGINT, event VARCHAR, data JSON
);
CREATE TABLE IF NOT EXISTS platform_settlements (
    term_id BIGINT PRIMARY KEY, premiums DECIMAL(18,2), benefits_due DECIMAL(18,2),
    interest_due DECIMAL(18,2), shortfall DECIMAL(18,2), investor_loss DECIMAL(18,2),
    platform_cover DECIMAL(18,2), platform_surplus DECIMAL(18,2), reserve_used DECIMAL(18,2),
    returned_to_owner DECIMAL(18,2), benefit_scale DECIMAL(9,6)
);
CREATE TABLE IF NOT EXISTS platform_net_positions (
    term_id BIGINT, address VARCHAR, role VARCHAR, net DECIMAL(18,2)
);

-- Monte Carlo ------------------------------------------------------------------
CREATE SEQUENCE IF NOT EXISTS sim_seq START 1;
CREATE TABLE IF NOT EXISTS sim_runs (
    run_id BIGINT PRIMARY KEY, created_at TIMESTAMP, segment VARCHAR, n_terms INTEGER,
    n_policies INTEGER, benefit_limit DECIMAL(18,2), premium DECIMAL(18,2), params JSON
);
CREATE TABLE IF NOT EXISTS sim_terms (
    run_id BIGINT, term_no INTEGER, n_claims INTEGER, benefits_paid DECIMAL(18,2),
    investor_loss DECIMAL(18,2), platform_cover DECIMAL(18,2), platform_net DECIMAL(18,2),
    low_risk_return DECIMAL(12,6), high_risk_return DECIMAL(12,6), max_loss_breached BOOLEAN
);
"""


def connect(path: Union[str, Path, None] = None, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open (and, if writable, initialise) the database."""
    path = Path(path or DEFAULT_DB)
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(path), read_only=read_only)
    if not read_only and has_table(con, "nfip_claims"):
        con.execute(SCHEMA)
    elif not read_only:
        # Views depend on nfip_claims; create only the record tables until data is loaded.
        con.execute(_schema_without_views())
    return con


def has_table(con: duckdb.DuckDBPyConnection, name: str) -> bool:
    return bool(con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [name]
    ).fetchone()[0])


def load_claims_csv(con: duckdb.DuckDBPyConnection, csv_path: Union[str, Path],
                    source: str = "OpenFEMA NfipClaims v3", state: Optional[str] = None) -> int:
    """(Re)load claims from a CSV produced by ``data.openfema``. Replaces existing rows."""
    con.execute(f"""
        CREATE OR REPLACE TABLE nfip_claims AS
        SELECT * FROM read_csv_auto('{Path(csv_path).as_posix()}', sample_size=-1, header=true)
    """)
    n = con.execute("SELECT count(*) FROM nfip_claims").fetchone()[0]
    con.execute("ALTER TABLE nfip_claims ADD PRIMARY KEY (id)")
    con.execute(SCHEMA)
    con.execute("INSERT INTO data_loads VALUES (?, ?, ?, ?)",
                [datetime.now(timezone.utc).replace(tzinfo=None), source, state, n])
    return n


def _schema_without_views() -> str:
    out, skip = [], False
    for stmt in SCHEMA.split(";"):
        if "CREATE OR REPLACE VIEW" in stmt:
            continue
        out.append(stmt)
    return ";".join(out)
