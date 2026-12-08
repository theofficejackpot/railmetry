# railmetry

An open-source rail data platform: official US federal data (FRA, STB, BTS, plus linked NOAA, NHTSA,
FEMA sources) in Postgres/PostGIS, with statistical models, optimization, and an AI agent published
on a self-hosted site. Independent project, not affiliated with any railroad or agency
(see [DISCLAIMER.md](DISCLAIMER.md)).

## Quick start (local)
```bash
brew install postgresql@18 r uv        # Quarto: https://quarto.org/docs/get-started/
createdb railmetry_dev
cd python/railmetry
uv sync
uv run railmetry check-sources          # are all upstream sources reachable?
uv run railmetry refresh                # migrate + load FRA, STB, FARS, FEMA, NARN, NWS (set SOCRATA_APP_TOKEN)
uv run railmetry refresh --source fra_crossing_history
uv run railmetry build-crossing-snapshots --all-origins
cd ../..
R CMD INSTALL r/railmetry               # install the local R package before running R scripts
Rscript r/railmetry/scripts/run_crossing_models.R
Rscript r/railmetry/scripts/fit_rolling_origins.R /tmp/rolling_origins
Rscript r/railmetry/scripts/run_service_backtest.R
cd python/railmetry
uv run railmetry run-allocator
uv run railmetry run-rolling-backtest --manifest /tmp/rolling_origins/manifest.json
uv run railmetry run-feasibility
uv run pytest -q
cd ../../site && quarto render
```

## Layout
`python/railmetry` ingestion & optimization | `db/` migrations + `schema.sql` + `SCHEMA.md` | `r/railmetry` R package & model scripts | `site` Quarto | `deploy` migration/sync/publish/server scripts | `docs/PLAN.md` roadmap and verified sources.

## Roadmap
Phase 1 foundation, 2 Rail Service Pulse, 3 Crossing Risk Map, 4 hazmat + weather models,
5 blocking solver, 6 FARS-FRA linkage, 7 "Ask the Rail Network" agent. See `docs/PLAN.md`.
