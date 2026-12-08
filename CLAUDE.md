# railmetry: guidance for coding agents

Open-source US rail data platform. Python ingests official federal data into Postgres/PostGIS and
runs spatial matching, Fellegi-Sunter linkage, and capital-allocation MIPs; R fits statistical
models and publishes a Quarto static site (served via nginx on a dedicated server or static host).
Full roadmap & verified source table: `docs/PLAN.md`. Current DB DDL snapshot: `db/schema.sql` & `db/SCHEMA.md`.

## Ground rules
- Official APIs / bulk downloads only. No scraping. Browser automation only where explicitly allowed.
  One approved exception (non-commercial proof of concept): `stb_filings` reads file links from STB's
  Rail Service Data page, fetches each file once, and pauses (`DELAY_SECONDS = 0.25`) sequentially
  between requests. **Never parallelize HTTP requests to `stb.gov` or widen this exception.**
- "Not affiliated" disclaimer stays on the site; never use railroad logos.
- Risk scores carry careful wording and are explained on `site/methods.qmd`. Favor simple, defensible
  models and document why. Public pages publish aggregate rollups only—never crossing-level hit lists.
- Never commit secrets (`.env`, `deploy/publish.env`, tokens, keys). The deploy key is deploy-only.
- Rate-limit any future API/agent endpoints from day one (`deploy/nginx/railmetry.conf`).

## Layout (authoritative map)
- `python/railmetry/src/railmetry/`:
  - `sources/` — loaders (`base.py`, `socrata.py`, `stb.py`, `stb_filings.py`, `fema.py`, `fars.py`, `narn.py`, `nws.py`, `REGISTRY`/`DEFAULT` in `__init__.py`)
  - `db.py` — advisory-locked, `sha256`-verified SQL migration runner & selective `refresh_marts()`
  - `crossings.py` — single-pass chronological Form 71 as-of snapshots & single-query 17-field churn audit
  - `trackmatch.py` / `sections.py` — accident-to-NARN matching and arc-stitched/simplified `mart.subdivision` builder
  - `linkage.py` — Fellegi-Sunter FARS<->FRA fatal crash linkage
  - `allocation_core.py` / `allocator.py` / `feasibility.py` — HSM EB + HiGHS MCKP MIP capital allocator, rolling backtests & closure propensity
  - `contracts.py` — `TypedDict` schemas for `mart.model_run.metrics` JSONB contracts
  - `cli.py` / `cli_reports.py` / `check_sources.py` — CLI entry point, console printers, source prober
- `db/`: `migrations/0001..0025*.sql` (add a new numbered file; **never edit an applied one**), `schema.sql` (CI-verified snapshot via `db/dump_schema.py`), `SCHEMA.md` (lineage + `mart.model_run` variant registry).
- `r/railmetry/`: R package (`R/{db,pulse,backtest,congestion,crossing_models}.R` — note: R helpers intentionally keep the historical `rk_` prefix from `railkit`, e.g. `rk_connect`, `rk_pulse`, `rk_latest_run`), `tests/testthat/`, and offline modeling scripts:
  - `r/railmetry/scripts/run_crossing_models.R` (persists Stages 1–4 into `mart.model_run` / `mart.crossing_model_scores`)
  - `r/railmetry/scripts/fit_rolling_origins.R` (fits 4 rolling origins + 10-yr origin -> CSVs + `manifest.json`)
  - `r/railmetry/scripts/run_service_backtest.R` (incrementally persists `_backtest.qmd` tables into `mart.service_backtest_*`)
- `site/`: Quarto site with 3 nav sections (`Operations`, `Safety`, `Research`) + 10 pages under `site/pages/` (+ `_backtest.qmd` partial), `index.qmd`, `methods.qmd`, `map.js` (reads gitignored `map-data.js`), `post-render.R`.
- `deploy/`: `_common.py`, `migrate.py` (local/remote SSH migration runner), `sync_db.py` (atomic compressed DB sync), `publish.sh`, `render-site.sh` (`--weather-only` for daily forecast), `setup.sh`, `backup.sh`, `restore-test.sh`, `deploy-hook.sh`, `nginx/`, `systemd/`.

## Commands & End-to-End Pipeline DAG
(Run Python commands from `python/railmetry`; Postgres 18 bin on PATH: `/opt/homebrew/opt/postgresql@18/bin`; Quarto: `~/.local/opt/quarto/bin`)

```bash
# 1. Ingestion & derived marts (DB: RAILMETRY_DSN, default postgresql:///railmetry_dev)
uv run railmetry check-sources                          # read-only upstream probe
uv run railmetry migrate                                # apply db/migrations/*.sql
uv run railmetry refresh [--source X] [--force]         # load sources + changed marts/linkage/track/subdivisions/nws
uv run railmetry refresh --source fra_crossing_history  # opt-in 5M+ row Form 71 revision history
uv run railmetry build-crossing-snapshots [--all-origins]
uv run railmetry status                                 # show latest refresh_log per source
# Other CLI subcommands: refresh-marts, link-fars-fra, match-track, build-sections

# 2. Offline R models & persisted backtests (DB: RAILMETRY_DB, default railmetry_dev)
Rscript r/railmetry/scripts/run_crossing_models.R
Rscript r/railmetry/scripts/fit_rolling_origins.R /tmp/rolling_origins
Rscript r/railmetry/scripts/run_service_backtest.R      # incremental (use --full for cold rebuild)

# 3. Python capital allocator, rolling backtest & closure feasibility (-> mart.model_run)
uv run railmetry run-allocator
uv run railmetry run-rolling-backtest --manifest /tmp/rolling_origins/manifest.json
uv run railmetry run-feasibility

# 4. Site render & tests
cd site && quarto render                                # or deploy/render-site.sh --weather-only
cd python/railmetry && uv run pytest -q                 # session-scoped throwaway DB, no network (~4s)
Rscript -e 'testthat::test_local("r/railmetry")'        # set RAILMETRY_DB=railmetry_dev for DB tests
uv run --project python/railmetry python db/dump_schema.py --dsn postgresql:///railmetry_dev --check
```

## Profiling Python Hotspots (`py-spy`)
Python is the only compiled/native-extension runtime in this repo (no Flutter, Rust, PHP, or Node.js). Use `py-spy` via `uv tool run` with `--native --subprocesses` (captures SciPy/HiGHS/NumPy C++ frames inside `uv run`'s child Python interpreter):
```bash
uv tool run py-spy record --native --subprocesses -o /tmp/allocator.svg -- \
  uv run --project python/railmetry railmetry run-allocator
# Live top on a running refresh/matching job (macOS SIP requires sudo; Linux needs ptrace_scope=0 or sudo)
sudo py-spy top --native --pid <pid>
```
Primary hotspots: `allocator.py` / `feasibility.py` (HiGHS MIP, `cKDTree`), `trackmatch.py` / `sections.py` (spatial matching against NARN), `sources/stb_filings.py` (spreadsheet parsing).

## Data gotchas (details in `docs/PLAN.md`)
- Socrata: use `/resource/<id>.json` with `$select`, never `/api/views/.../rows.csv` (sunset 2026-12-22). Nulls are omitted from JSON. Set `SOCRATA_APP_TOKEN` for faster pulls.
- STB EP 724: portal `opendata.stb.gov` (beta); legacy xlsx ends 2026-12-31.
- Form 54 locations before ~2011 are mostly `0, 0` (not null): treat as missing. Track matching uses 2000 on, usable from ~2012. `clean.fra_accidents` can have multiple rows per `reportkey` (multi-consist/joint reports); deduplicate by `reportkey` when computing per-accident totals.
- `clean.fra_crossing_inventory` (unique `crossing_id`) and `clean.fra_crossing_incidents` (unique `reportkey`) are deduplicated in Migration `0024`. Filter `is_open` on inventory.
- FARS `RAIL` holds the 7-char crossing ID (populated only on crossing crashes, ~0.4%). Bulk zips load 2015–2024; CrashAPI blocks bots.
- FRA Form 57 `statecode` is often missing on recent rows: link by location, not state.
- `public.try_date()` / `try_numeric()` / `try_int()` use `pg_input_is_valid()` (`PARALLEL SAFE`), reject `NaN`/`Infinity`, and parse ISO timestamps timezone-invariantly.
- `stats::mad()` in R already multiplies by `1.4826`—never multiply by `1.4826` again.

## Phase status
- **1–3, 6 done:** ingestion, 25 migrations + `db/schema.sql`, Rail Service Pulse + persisted backtest + Congestion, Crossing Risk (4-stage leak-free as-of snapshots + 17-field churn audit), Capital Allocation MIP + Closure Feasibility, FARS–FRA linkage, Hot-Bearing Trends case study, Quarto site, deploy/sync scripts + Python/R/shell CI.
- **Pending:** Shiny explorer & PMTiles map layer (Phase 3), Phase 4 (FRA hazmat + NOAA daily weather denominators), Phase 5 (blocking solver; RAS data unverified), Phase 7 (agent).
