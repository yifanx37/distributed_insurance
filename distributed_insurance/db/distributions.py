"""Read the report's claim distributions out of DuckDB."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

import duckdb
import numpy as np


@dataclass(frozen=True)
class Segment:
    segment: str
    zone_group: str
    elevated: bool
    pre_1975: bool
    annual_claim_prob: float
    n_claims: int
    mean_severity: float
    p50: float
    p95: float
    p99: float
    expected_annual_loss: float


def list_segments(con: duckdb.DuckDBPyConnection) -> List[Segment]:
    rows = con.execute("""
        SELECT segment, zone_group, elevated, pre_1975, annual_claim_prob, n_claims,
               mean_severity, p50, p95, p99, expected_annual_loss
        FROM segment_stats
    """).fetchall()
    return [Segment(*r) for r in rows]


def get_segment(con: duckdb.DuckDBPyConnection, name: str) -> Segment:
    """Find a segment by its full name or an unambiguous fragment."""
    segs = list_segments(con)
    exact = [s for s in segs if s.segment == name]
    if exact:
        return exact[0]
    matches = [s for s in segs if name.lower() in s.segment.lower()]
    if len(matches) != 1:
        options = "\n  ".join(s.segment for s in segs)
        raise ValueError(f"segment {name!r} matches {len(matches)} segments; choose one of:\n  {options}")
    return matches[0]


def severities(con: duckdb.DuckDBPyConnection, segment: Segment,
               min_year: Optional[int] = None) -> np.ndarray:
    """All building payments in a segment (the empirical severity distribution)."""
    sql = """
        SELECT building_paid FROM claims_modeled
        WHERE zone_group = ? AND elevated = ? AND pre_1975 = ?
    """
    params = [segment.zone_group, segment.elevated, segment.pre_1975]
    if min_year is not None:
        sql += " AND year_of_loss >= ?"
        params.append(min_year)
    vals = np.array([r[0] for r in con.execute(sql, params).fetchall()], dtype=float)
    if vals.size == 0:
        raise ValueError(f"no claims for {segment.segment}")
    return vals


def severity_with_ids(con: duckdb.DuckDBPyConnection, segment: Segment):
    rows = con.execute("""
        SELECT id, building_paid FROM claims_modeled
        WHERE zone_group = ? AND elevated = ? AND pre_1975 = ?
    """, [segment.zone_group, segment.elevated, segment.pre_1975]).fetchall()
    return np.array([r[0] for r in rows]), np.array([r[1] for r in rows], dtype=float)
