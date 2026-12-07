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
uv run railmetry refresh                # migrate + load FRA and STB data (set SOCRATA_APP_TOKEN to speed up)
uv run pytest -q
cd ../../site && quarto render
```

## Layout
`python/railmetry` ingestion | `db/migrations` schema | `r/railmetry` R readers | `site` Quarto |
`deploy` droplet provisioning, nginx, systemd | `docs/PLAN.md` roadmap and verified sources.

## Roadmap
Phase 1 foundation, 2 Rail Service Pulse, 3 Crossing Risk Map, 4 hazmat + weather models,
5 blocking solver, 6 FARS-FRA linkage, 7 "Ask the Rail Network" agent. See `docs/PLAN.md`.
