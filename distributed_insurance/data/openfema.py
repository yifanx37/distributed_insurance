"""Download NFIP flood insurance claims from FEMA's OpenFEMA API.

The FloodSmart "Flood Insurance Data" page only offers summary Excel files; the
claim-level data the report used (amountPaidOnBuildingClaim, ratedFloodZone,
elevatedBuildingIndicator, latitude, ...) is OpenFEMA's "NFIP Redacted Claims"
dataset. This module finds the current version of that dataset from FEMA's
catalog, pages through it (10,000 rows per request), retries on errors, and
can resume an interrupted download.

Usage:
    python -m distributed_insurance.data.openfema --state FL --out data/nfip_claims_FL.csv
    python -m distributed_insurance.data.openfema --state TX --years 2017 2017 --out tx_2017.csv
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from typing import Dict, Iterator, List, Optional

import requests

BASE = "https://www.fema.gov/api/open"
CATALOG = f"{BASE}/v1/OpenFemaDataSets"
PAGE_SIZE = 10_000  # OpenFEMA's maximum $top


def latest_version(dataset: str = "NfipClaims", session: Optional[requests.Session] = None) -> int:
    """Look up the dataset's current API version in FEMA's catalog."""
    s = session or requests.Session()
    r = s.get(CATALOG, params={"$filter": f"name eq '{dataset}'", "$select": "name,version",
                               "$orderby": "version desc"}, timeout=60)
    r.raise_for_status()
    rows = r.json()["OpenFemaDataSets"]
    if not rows:
        raise RuntimeError(f"dataset {dataset} not found in the OpenFEMA catalog")
    return int(rows[0]["version"])


def build_filter(state: Optional[str] = None, year_from: Optional[int] = None,
                 year_to: Optional[int] = None, extra: Optional[str] = None) -> Optional[str]:
    parts = []
    if state:
        parts.append(f"state eq '{state.upper()}'")
    if year_from is not None:
        parts.append(f"yearOfLoss ge {year_from}")
    if year_to is not None:
        parts.append(f"yearOfLoss le {year_to}")
    if extra:
        parts.append(f"({extra})")
    return " and ".join(parts) or None


class OpenFemaClient:
    def __init__(self, dataset: str = "NfipClaims", version: Optional[int] = None,
                 retries: int = 6, pause: float = 0.2) -> None:
        self.session = requests.Session()
        self.dataset = dataset
        self.version = version or latest_version(dataset, self.session)
        self.url = f"{BASE}/v{self.version}/{dataset}"
        self.retries = retries
        self.pause = pause

    def _get(self, params: Dict[str, str]) -> dict:
        for attempt in range(self.retries):
            try:
                r = self.session.get(self.url, params=params, timeout=180)
                if r.status_code == 200:
                    return r.json()
                err = f"HTTP {r.status_code}"
            except (requests.RequestException, ValueError) as e:
                err = str(e)
            wait = min(2 ** attempt, 60)
            print(f"  retry {attempt + 1}/{self.retries} after error: {err} (waiting {wait}s)",
                  file=sys.stderr)
            time.sleep(wait)
        raise RuntimeError(f"giving up on {self.url} {params}")

    def count(self, filter_: Optional[str] = None) -> int:
        params = {"$top": "1", "$inlinecount": "allpages", "$select": "id"}
        if filter_:
            params["$filter"] = filter_
        return int(self._get(params)["metadata"]["count"])

    def pages(self, filter_: Optional[str] = None, select: Optional[List[str]] = None,
              start: int = 0) -> Iterator[List[dict]]:
        """Yield pages of records, ordered by id so paging is stable."""
        skip = start
        while True:
            params = {"$top": str(PAGE_SIZE), "$skip": str(skip), "$orderby": "id"}
            if filter_:
                params["$filter"] = filter_
            if select:
                params["$select"] = ",".join(select)
            rows = self._get(params)[self.dataset]
            if not rows:
                return
            yield rows
            skip += len(rows)
            if len(rows) < PAGE_SIZE:
                return
            time.sleep(self.pause)


def download_csv(out: str, state: Optional[str] = None, year_from: Optional[int] = None,
                 year_to: Optional[int] = None, select: Optional[List[str]] = None,
                 extra_filter: Optional[str] = None) -> int:
    """Download matching claims to ``out`` (CSV). Resumes if ``out`` is partial."""
    client = OpenFemaClient()
    flt = build_filter(state, year_from, year_to, extra_filter)
    total = client.count(flt)
    print(f"{client.url}  filter={flt!r}  records={total:,}")

    done = 0
    if os.path.exists(out):
        with open(out, newline="") as f:
            done = max(sum(1 for _ in f) - 1, 0)
        if done >= total:
            print(f"{out} already complete ({done:,} rows)")
            return done
        print(f"resuming at row {done:,}")

    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    mode = "a" if done else "w"
    writer = None
    start = time.time()
    with open(out, mode, newline="") as f:
        for rows in client.pages(flt, select, start=done):
            if writer is None:
                fields = list(rows[0].keys())
                writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                if mode == "w":
                    writer.writeheader()
            writer.writerows(rows)
            f.flush()
            done += len(rows)
            rate = done / max(time.time() - start, 1e-9)
            print(f"  {done:,}/{total:,} rows ({done / total:.0%})  {rate:,.0f} rows/s")
    return done


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state", help="two-letter state code, e.g. FL (omit for all states)")
    ap.add_argument("--years", nargs=2, type=int, metavar=("FROM", "TO"), help="yearOfLoss range")
    ap.add_argument("--select", help="comma-separated fields to keep (default: all)")
    ap.add_argument("--filter", help="extra OData filter, e.g. \"ratedFloodZone eq 'AE'\"")
    ap.add_argument("--out", required=True, help="output CSV path")
    a = ap.parse_args(argv)
    yf, yt = a.years if a.years else (None, None)
    select = [s.strip() for s in a.select.split(",")] if a.select else None
    n = download_csv(a.out, a.state, yf, yt, select, a.filter)
    print(f"done: {n:,} rows -> {a.out}")


if __name__ == "__main__":
    main()
