# railmetry: roadmap and verified data sources

## Context
An open-source rail data platform (**railmetry**: R + Python package, official federal data only) with a live site on one hardened DigitalOcean droplet.

Goal of this plan: lock the repo layout and make Phase 1 executable. Phases 2-7 are outlined and get their own detailed plans when reached. **Phase 3 (crossing risk) is the first externally useful milestone.**

## Decisions
- Repo: monorepo, public on GitHub. Package name `railmetry`; repo/dir name `railmetry`.
- Python (`uv`, py3.12) owns ingestion/ETL, FastAPI, OR-Tools, RAG agent. R owns modeling, forecasting, viz, Shiny, Quarto pages. Postgres/PostGIS is the shared store between them.
- Data lands in Postgres schemas: `raw` (as-downloaded, with source URL + fetch timestamp), `clean` (typed, deduped), `mart` (model-ready).
- Local dev via Homebrew (R, Quarto, postgresql+postgis) so no Docker dependency. Same schema migrations run locally and on the droplet.
- Every loader: official API/bulk download only, idempotent, records provenance, has a fixture-based test.

## Server topology (one dedicated droplet, ~4 GB, separate from any other sites)
```
domain (nginx + Let's Encrypt)
  /        -> Quarto static site
  /tiles/  -> PMTiles (nginx byte-range serving; built from NARN/crossings)
  /apps/   -> Shiny Server (open source) model explorers
  /api/    -> FastAPI (data endpoints + agent, rate-limited from day one)
  PostgreSQL + PostGIS
systemd weekly timer -> pull FRA/STB/BTS -> rerun models -> re-render site
GitHub Actions (public repo) -> deploy over SSH
```
CDN: **deferred**; add the Cloudflare proxy only if traffic appears (it also hides the droplet IP). Uptime monitor + nightly `pg_dump` to object storage (or snapshots) are in Phase 1.

## Repo layout
```
railmetry/
  CLAUDE.md                              # conventions, ground rules, phase status, commands, so Claude Code can continue the build
  README.md  LICENSE  DISCLAIMER.md      # "not affiliated"; no railroad logos
  python/railmetry/   (pyproject.toml, src/railmetry/{sources,db,cli}.py, tests/)
    sources/fra_accidents.py fra_crossings.py stb_metrics.py   # Phase 1
  r/railmetry/        (DESCRIPTION, R/, tests/testthat/)           # thin DB readers + helpers
  db/migrations/    (numbered .sql; PostGIS enabled)
  site/             (Quarto project: index, methods, pages/)
  apps/shiny/       (Phase 3)
  api/              (FastAPI, Phase 7)
  deploy/           (nginx conf, systemd units+timers, setup.sh, backup.sh)
  .github/workflows/ (ci.yml, deploy.yml)
  docs/PLAN.md      (living copy of this plan; tick phases off)
```

## Phase 1 (detailed)
Deliverables to write first: (a) `deploy/setup.sh` provisioning script (packages, nginx vhost with the routes above, ufw, systemd units/timer), (b) repo structure + first FRA/STB loaders with tests and caching, (c) `CLAUDE.md`, (d) Quarto skeleton + GitHub Actions deploy.
1. **Local env**: `brew install r quarto postgresql@16 postgis`; `uv` project; create `railmetry_dev` DB; `git init`.
2. **DB + migrations**: `0001_extensions_schemas.sql` (postgis, schemas raw/clean/mart), `0002_fra_accidents`, `0003_stb_metrics`, plus a `refresh_log` table (source, fetched_at, row_count, hash).
3. **Loaders** (`python/railmetry/sources/`): FRA accidents via the FRA data portal (data.transportation.gov / Socrata API), STB EP 724 weekly service metrics (bulk file). Crossing inventory/incidents are Phase 3 but reuse the same loader base class. Shared base: download, hash, skip-if-unchanged, upsert, log.
4. **CLI**: `railmetry refresh [--source fra|stb|all]`; this is what the weekly timer calls.
5. **R package skeleton**: `railmetry::read_accidents()`, `read_stb()` via DBI/RPostgres; one testthat test.
6. **Quarto skeleton**: home, "Methods & data" page (sources, caveats, disclaimer), placeholder Service Pulse page; `quarto render` works locally.
7. **Droplet** (`deploy/setup.sh`, run once by hand, then documented): ~4 GB droplet; non-root sudo user, SSH keys only, ufw (22/80/443), fail2ban, unattended-upgrades; nginx + certbot; Postgres+PostGIS; R + Shiny Server; Python/uv. Backups: nightly `pg_dump` to DO Spaces (or snapshots); uptime monitor (UptimeRobot/free tier).
8. **Weekly refresh**: `railmetry-refresh.service` + `.timer` (systemd), logs to journald, failure -> email/alert.
9. **CI/CD**: `ci.yml` (pytest, testthat, quarto render); `deploy.yml` (on main: SSH deploy via restricted key, rsync site, restart units).

**Phase 1 exit criteria**: `railmetry refresh` populates FRA + STB tables locally and on the droplet; site is live over HTTPS with the methods page; timer has run once unattended; backup restores to a scratch DB.

## Verified data sources (probed 2026-12-06; re-verify at implementation)
All US-government, no key needed for small pulls. Use Socrata `/resource/<id>.json|.csv` (NOT `/api/views/.../rows.csv`, which has a Sunset of 22 Dec 2026); add an app token for production pulls.

| Source | Endpoint / ID | Size, cadence | Notes |
|---|---|---|---|
| FRA Form 54 accidents | data.transportation.gov `85tf-25kj` | 225,826 rows, 1975-2026-09; ~quarterly lag | ~150 cols; only ~32% have lat/lon; no trains/day; `gxid` for crossing events; damage threshold changes by year |
| FRA Form 57 crossing incidents | `7wn6-i5b9` | 251,926 rows | no lat/lon; `gradecrossingid` present on ~98% -> join to inventory; |
| FRA Form 55a casualties | `rash-pd2d` | 1.15M rows | joins on `incidentkey`/`reportkey` |
| FRA Form 71 crossing inventory | `m2f8-22s6` (current, decoded); `xp92-5xme` raw codes; `vhwz-raag` = 5M-row revision history, don't use for current state | 438,970 rows; **242,715 open** (`crossingclosed='No'`), 242,051 with lat/lon, 160,736 with AADT | text-typed numerics; sentinel 1970-01-01 dates; trains/day from `totaldaylightthrutrains`, `totalnighttimethrutrains`, `movementsperday`; inventory holds current values only |
| STB EP 724 | opendata.stb.gov Opendatasoft API, dataset `ep724-public-data` | 1.49M rows long format, weekly, 2017-2026; 5,000 req/day | legacy consolidated xlsx **discontinued after 2026-12-31**; portal is beta, license page 404; CPKC restatement and CSXT Oct 27-29 2026 gap; portal has NO amendment flag (verified); loader warns on duplicate keys |
| BTS NARN lines | ArcGIS FeatureServer `NTAD_North_American_Rail_Network_Lines/0` (services.arcgis.com/xOi1kZaI0eWDREZv) | 302,774 polylines, max 2000/page | includes Canada/Mexico; no traffic density; yards + nodes layers exist |
| STB weekly filings | spreadsheet links on stb.gov/reports-data/rail-service-data | one file per railroad per week; five railroads from 2017 | values as filed, used for backtests; no API, so links are read from the page; mostly PDF before 2017 |
| BTS freight indicators | data.bts.gov `y5ut-ibwt` | 27,335 rows, updated 2026-12-01 | mostly re-publishes STB series; low priority |
| FEMA declarations | `https://www.fema.gov/api/open/v2/DisasterDeclarationsSummaries` | ~70.7K rows, OData paging | one row per county/disaster; `hash` for change detection |
| NOAA Storm Events | ncei.noaa.gov/pub/data/swdi/stormevents/csvfiles/ | yearly gz CSV | take newest `cYYYYMMDD` per year; county FIPS only if `CZ_TYPE='C'`; sparse lat/lon |
| NOAA AORC (new) | AWS Open Data `noaa-nws-aorc` | hourly gridded, 1979- | precip/temp/wind for weather effects; large, so subset to rail corridors |
| NHTSA FARS | static.nhtsa.gov/nhtsa/downloads/FARS/{YEAR}/National/FARS{YEAR}NationalCSV.zip | 2022, 2023 OK; 2024 404 | CrashAPI blocks bots (use bulk); **`RAIL` crossing-ID field unverified**, check a real file before Phase 6 |
| STB Public Use Waybill (new) | stb.gov/reports-data/waybill | 2016-2024 listed | freight demand for Phase 5 fallback; confirm download format/terms |
| Amtrak routes/stations/GTFS (new, optional) | BTS NTAD + Amtrak GTFS | small | passenger context layer |
| eCFR 49 CFR (RAG) | ecfr.gov versioner API `full/{date}/title-49.xml?part=N` | ~40 FRA parts | needs `Accept-Encoding: gzip`; fetch once + scheduled refresh; GovInfo bulk XML as backup |

**Dropped:** PHMSA hazmat (no API/bulk file; only an interactive export tool). Phase 4 uses FRA Form 54 hazmat-release fields + NOAA weather.
**Pending manual check:** INFORMS RAS 2026 data on Kaggle (competition closed 2026-08-21; registration/rules gate; contents and license unverified). FRA compliance manuals returned 403 to automation, so the agent corpus starts with regulations only.

## Status (2026-12-06)
Phase 1 done locally (droplet not yet provisioned). Phase 2 done. Phase 3 done except the Shiny
explorer and PMTiles layer. Phase 6 done. A walk-forward backtest of service forecasts and alert rules
(STB weekly filings, 2017 on) was added to Phase 2, as were terminal congestion episodes and a
track-section view (BTS network lines matched to accidents, 2012 on). Weather likelihood still needs NOAA.
A Weather Watch map overlays the NWS 7-day forecast and congested terminals on subdivisions. Phases 4, 5, 7 not started. Sources still only probed,
not loaded: NOAA Storm Events / AORC, STB waybill, Amtrak, eCFR.

## Phases 2-7 (outline)
| Phase | Deliverable | Key choices to settle then |
|---|---|---|
| 2 | Rail Service Pulse | forecast method (ETS/Prophet-style vs ARIMA via `fable`), anomaly rule, FEMA overlay join |
| 3 | Crossing Risk Map + Shiny explorer (first milestone) | Poisson vs NB (`MASS::glm.nb`) vs XGBoost, exposure offset trains x vehicles/day, hold out latest years, interpretable vs ranking comparison; careful wording on risk scores |
| 4 | FRA hazmat-release + NOAA weather models (PHMSA dropped) | join keys (date/location; 68% of Form 54 lacks lat/lon, so county/date joins), logistic for release |
| 5 | RAS blocking solver | OR-Tools MIP vs heuristic; score in R on RAS 2026 data if accessible, else fallback: NARN graph + STB Public Use Waybill demand |
| 6 | FARS<->FRA linkage | blocking on date/location, Fellegi-Sunter-style scoring, manual-review sample for precision/recall |
| 7 | Ask the Rail Network | pgvector or tantivy + RRF hybrid retrieval over FRA regs, PostGIS tool queries, per-IP rate limit from day one |

Cross-cutting: Tableau Public dashboard (embed, built from exported `mart` tables) any time after Phase 3.

## Risks / open items
- Endpoints verified once on 2026-12-06 (see table); loaders must fail loudly on schema drift. STB portal is beta; Socrata legacy download URLs sunset 2026-12-22.
- RAS 2026 data access/terms unknown until checked on Kaggle.
- Crossing inventory is ~243K open crossings (not ~200K); trains/day and AADT are current-value only.
- 4 GB RAM is tight for Postgres + Shiny + FastAPI + R model fits; fit models offline/weekly, serve precomputed results, keep XGBoost training off the request path.
- Crossing inventory has known data-quality issues (stale exposure fields); document in methods.
- Project naming: dir `railmetry` vs product `railmetry`.

## Verification
- `uv run pytest` and `Rscript -e 'testthat::test_local("r/railmetry")'` pass using fixtures (no network).
- `railmetry refresh --source all` against local DB; row counts and `refresh_log` sane; second run is a no-op.
- `quarto render site/` succeeds; open locally.
- On droplet: `curl -I https://<domain>` returns 200 with valid cert; `systemctl list-timers` shows refresh; `journalctl -u railmetry-refresh` clean; `pg_restore` of the latest backup into a scratch DB works; `nmap`/`ufw status` shows only 22/80/443.
