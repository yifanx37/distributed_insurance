# Distributed Insurance Platform

A Python version of the smart-contract platform from the Illinois Risk Lab
report *Developing Smart Contracts for Distributed Insurance* (Spring 2022).
The FEMA flood claims it is tested on are stored in a DuckDB database inside
the package. Everything is included, so no API calls are needed to use it.

- **Platform:** sign-ups, premiums, investor capital and risk tokens, claims,
  the stake-trading market and end-of-term settlement. It reproduces the
  report's Figure 1 to the cent.
- **Database** (`data/nfip.duckdb`): all 448,618 Florida NFIP claims (OpenFEMA
  "NFIP Redacted Claims" v3, refreshed Aug 2026). It also holds the report's 8
  claim distributions, every platform term you save, and every simulation run.
- **Simulation:** Monte Carlo runs of the platform, pricing policies and
  sizing investor capital from the real claim distributions.

## Install and run

```bash
pip install -e .            # installs duckdb, numpy, pandas, requests and the `nfip-insurance` command
nfip-insurance segments     # or: python -m distributed_insurance segments
```

| Command | What it does |
|---|---|
| `segments` | The report's 8 claim distributions (flood zone × elevated × pre/post-1975) |
| `example [--save]` | The report's §2.5 / Figure 1 example; `--save` writes the term to the DB |
| `simulate --all --terms 200 --seed 42` | Monte Carlo for every segment, stored in `sim_runs` / `sim_terms` |
| `simulate --segment "500-year / elevated / pre" --persist` | One segment. `--persist` also stores every term's full records |
| `results [RUN_ID ...]` | Summary of stored runs |
| `sql "SELECT ..."` | Any query against the database |
| `build-db --download --state FL` | Refresh claims from FEMA's OpenFEMA API (any state; about 5 min for FL) |
| `build-db --csv FILE` | Load claims from a CSV |

`simulate` options: `--policies`, `--limit` (benefit cap, default 250,000),
`--load` (premium margin), `--confidence` (tail the capital must cover),
`--low-rate/--low-max-loss`, `--high-rate/--high-max-loss`, `--high-share`, `--investors`.

Use `--db PATH` or the `NFIP_DB` environment variable to point at another database file.

## Database contents

| Table / view | Contents |
|---|---|
| `nfip_claims` | Raw claims, 84 FEMA columns, primary key `id` |
| `claims_modeled` (view) | Claims with a building payment, tagged `zone_group`, `elevated`, `pre_1975`, `annual_flood_prob` |
| `segment_stats` (view) | The 8 distributions: count, estimated properties, mean, percentiles (p10–p99), expected annual loss |
| `platform_terms`, `platform_tokens`, `platform_policyholders`, `platform_positions`, `platform_claims`, `platform_trades`, `platform_events`, `platform_settlements`, `platform_net_positions` | Saved platform terms. `platform_claims.source_claim_id` points to the real `nfip_claims.id` each simulated loss was drawn from |
| `sim_runs`, `sim_terms` | Monte Carlo runs (parameters and pricing as JSON) and per-term outcomes |
| `data_loads` | When and from where claims were loaded |

Example: which real flood events drove the simulated losses?

```sql
SELECT n.floodEvent, count(*) AS claims, sum(c.benefit_paid) AS paid
FROM platform_claims c JOIN nfip_claims n ON n.id = c.source_claim_id
GROUP BY 1 ORDER BY paid DESC LIMIT 10;
```

## How the data is modeled (report §3.3)

- **Flood zones:** zones starting with A or V (AE, VE, A01–A30, AH, AO, …) are the
  100-year floodplain, with a 1% annual flood chance. X, and its pre-1985 names B
  and C, are the 500-year floodplain, at 0.2%. Zone D and blank zones (about
  4,300 claims) are left out.
- **Building age:** "pre-1975" means `originalConstructionDate` is before 1975.
- **Claim size:** the claim amount is `amountPaidOnBuildingClaim`, and only claims
  with a payment above $0 are used. That leaves 294,192 modeled claims.
- **Claim frequency:** as in the report, each policy's yearly claim probability is
  its zone's flood probability. `est_properties_per_year` applies the report's
  "claims ÷ probability" estimate, averaged per year.
- **Dollars are nominal.** A 1995 claim is not adjusted for inflation.

## Simulation

For each segment:

1. **Pricing:** expected loss per policy = probability × mean claim (capped at the
   limit). A pre-simulation of the pool's yearly total gives its 1-in-100 loss.
   Investor capital is sized so premiums plus investors' maximum losses cover that
   loss. Premium = expected loss × (1 + load) + the interest owed to investors.
2. **Terms:** each term is a full run of the platform. Policyholders sign up,
   investors buy a low-risk token (3% interest, 10% max-loss) and a high-risk
   token (10% interest, 50% max-loss), floods happen at the segment's
   probability, and claim amounts are drawn from that segment's real payments.
   The platform then settles.
3. **Results:** `results` shows mean and worst return per token, how often
   investors lose money, how often losses exceed the investors' caps so the
   platform must pay (about 1% at the 99% setting), and the platform's average profit.

## Platform rules

- **Settlement** (derived from Figure 1): premiums must cover approved claims plus
  promised interest. Any shortfall is charged to investors in proportion to their
  risk (capital × max-loss), and no investor loses more than their max-loss. The
  platform's reserve covers the rest. If the reserve runs out, claims are scaled
  down. To change the rule, pass your own `settlement_model=`.
- **Claims:** one claim per policy per term, paid at settlement, capped at the
  benefit. `amount=` is the loss. Leave it out to claim the full benefit, as in the
  report. `claim_verifier=` is a hook for verifying claims.
- **Investing:** the platform refuses an investment if total promised interest
  would exceed premiums collected. Capital is used in whole stakes.
- **Trades:** the price is for the whole lot. Stakes in an open offer are locked,
  and the seller is paid immediately.
- **Money:** `Decimal` amounts in cents. Losses are allocated with the
  largest-remainder method, so they add up exactly.

## Layout

```
distributed_insurance/
  application/            platform lifecycle and orchestration
  contracts/              risk tokens, trading, and settlement models
  core/                   shared errors, money, and ledger primitives
  db/database.py        schema, claims loading, segment views
  db/distributions.py   segment lookups and claim samples
  db/store.py           saves platform terms to DuckDB
  simulation/           Monte Carlo and the report example
  data/openfema.py      OpenFEMA downloader (used by build-db --download)
  cli.py                command line
data/nfip.duckdb        the database
tests/                  23 tests (pytest)
```
