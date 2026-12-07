# railmetry: guidance for Claude Code

Open-source US rail data platform. Python ingests official federal data into
Postgres/PostGIS; R models and publishes through a Quarto site, Shiny apps and FastAPI on ONE
dedicated DigitalOcean droplet (not GitHub Pages; GitHub only hosts code and runs Actions).
Full plan and verified source table: `docs/PLAN.md`. Update phase status there as work finishes.

## Ground rules
- Official APIs / bulk downloads only. No scraping. Browser automation only where explicitly allowed.
  One approved exception (non-commercial proof of concept): `stb_filings` reads file links from STB's
  Rail Service Data page, fetches each file once, and pauses between requests. Do not widen it.
- "Not affiliated" disclaimer stays on the site; never use railroad logos.
- Risk scores carry careful wording and are explained on the Methods page. The maintainer must be able
  to explain every modeling choice: favor simple, defensible models and document why.
- Never commit secrets (`.env`, tokens, keys). The deploy key is deploy-only (forced command).
- No CDN yet (add Cloudflare proxy only if traffic appears). Rate-limit the agent from day one.

## Layout
- `python/railmetry/`  ingestion (`sources/`), `db.py` (migrations), `cli.py`, tests with fixtures.
- `db/migrations/`   numbered SQL; `raw.*` = verbatim JSONB, `clean.*` = typed materialized views,
  `mart.*` = model-ready. Add a new numbered file; never edit an applied one.
- `r/railmetry/`       thin DBI readers for `clean.*`. `site/` Quarto. `deploy/` server scripts.

## Commands (run from `python/railmetry`; Postgres 18 bin on PATH: /opt/homebrew/opt/postgresql@18/bin)
- `uv run railmetry check-sources`           probe every upstream source (read-only)
- `uv run railmetry migrate` / `refresh [--source X] [--force]` / `status`   (DB: `RAILMETRY_DSN`, default `postgresql:///railmetry_dev`)
- `uv run pytest -q`                       fixture-based, creates a throwaway DB, no network
- `Rscript -e 'testthat::test_local("r/railmetry")'` (set `RAILMETRY_DB=railmetry_dev` for DB tests)
- `quarto render` in `site/` (Quarto installed at `~/.local/opt/quarto/bin`)
- Set `SOCRATA_APP_TOKEN` for faster/safer FRA pulls (a no-token full refresh takes ~10+ min).

## Data gotchas (details in docs/PLAN.md)
- Socrata: use `/resource/<id>.json`, never `/api/views/.../rows.csv` (sunset 2026-12-22). Nulls are omitted from JSON.
- STB EP 724: portal `opendata.stb.gov` (beta); legacy xlsx ends 2026-12-31.
- Site: five detail pages behind `Operations` / `Safety` landing pages; the home page is "This week" (map in `site/map.js`, data written to ignored `site/map-data.js` at render). The service backtest is a tab (`pages/_backtest.qmd`).
- Home page map: `refresh` (no `--source`) rebuilds `mart.subdivision` and then `nws_forecast` (~10 min first run). A daily `railmetry-weather.timer` refreshes just the forecast on the server.
- STB weekly filings (`stb_filings`): incremental, links read from the stb.gov Rail Service Data page; `--force` re-parses stored sheets without downloading. Backtests must use only weeks <= the decision week.
- Form 54 locations before ~2011 are mostly `0, 0` (not null): treat as missing. Track matching (`railmetry match-track`, also run by `refresh`) uses 2000 on, usable from ~2012.
- Form 54 lat/lon on ~32% of rows. Crossing inventory has current values only; filter `is_open`.
- FARS `RAIL` holds the 7-char crossing ID (populated only on crossing crashes, ~0.4%). Bulk zips load for 2015-2024; CrashAPI blocks bots.
- FRA Form 57 `statecode` is often missing on recent rows: link by location, not state.
- PHMSA dropped (no bulk/API). INFORMS RAS 2026 data access unverified: check it manually on Kaggle.

## Phase status
- 1 done locally: loaders, migrations, tests, R package, Quarto site, deploy scripts + CI (droplet not yet provisioned).
- 2 done: Rail Service Pulse (robust STL anomalies, STL+ETS forecast, FEMA overlay).
- 3 done except Shiny explorer and PMTiles map layer: Crossing Risk (Poisson / NB / XGBoost, held-out years).
- 6 done: FARS-FRA linkage (Fellegi-Sunter, ID-labelled validation).
- 4 (FRA hazmat + NOAA weather), 5 (blocking solver; RAS data access unverified), 7 (agent): not started.
- Droplet provisioning, DNS, GitHub secrets, uptime monitor: manual, see docs/DEPLOY.md.
