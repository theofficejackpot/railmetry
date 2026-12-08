"""Railmetry: open-source US rail safety and operations analytics platform.

Key modules:
- `db`: Postgres connection + advisory-locked, sha256-verified SQL migration runner
- `sources`: Official federal API/bulk loaders (`REGISTRY`, `DEFAULT`)
- `crossings`: Single-pass point-in-time Form 71 snapshots & 17-field churn audit
- `trackmatch` / `sections`: Accident-to-NARN matching and subdivision geometry builder
- `linkage`: Fellegi-Sunter FARS<->FRA fatal crash record linkage
- `allocation_core` / `allocator` / `feasibility`: HSM EB + MCKP MIP capital allocation & closure propensity
- `contracts`: TypedDict schemas for `mart.model_run.metrics` JSONB payloads
- `cli` / `cli_reports`: Command-line entry point and terminal report formatters
"""
