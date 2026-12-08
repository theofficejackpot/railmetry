"""Command-line entry point for railmetry ingestion, migrations, and analytics."""
import argparse
import logging
import sys

from railmetry import allocator, check_sources, cli_reports, crossings, db, feasibility, linkage, sections, trackmatch
from railmetry.sources import DEFAULT, REGISTRY
from railmetry.sources.base import NotReady

# Derived step -> the sources it is built from. A refresh runs a step only if one of them was asked for.
DERIVED = {
    "marts": {"fra_accidents", "fra_crossing_incidents", "fra_crossing_inventory", "fars_crashes"},
    "linkage": {"fra_crossing_incidents", "fra_crossing_inventory", "fars_crashes"},
    "track": {"fra_accidents", "narn_lines"},
    "crossing_snapshots": {"fra_crossing_inventory", "fra_crossing_history"},
}

DERIVED_TARGET = {
    "linkage": "mart.fars_fra_links",
    "track": "mart.accident_track",
    "crossing_snapshots": "mart.crossing_snapshots",
}


def derived_steps(names) -> list[str]:
    return [step for step, inputs in DERIVED.items() if inputs & set(names)]


def _table_empty(conn, table: str) -> bool:
    return conn.execute(f"SELECT NOT EXISTS (SELECT 1 FROM {table})").fetchone()[0]


def _unpopulated_mart_sources(conn) -> set[str]:
    """Return upstream source names for any mart matview in MART_VIEW_DEPS that is unpopulated or empty."""
    sources: set[str] = set()
    rows = conn.execute(
        "SELECT matviewname, ispopulated FROM pg_matviews WHERE schemaname = 'mart'"
    ).fetchall()
    for name, is_populated in rows:
        deps = db.MART_VIEW_DEPS.get(name)
        if deps and ((not is_populated) or _table_empty(conn, f"mart.{name}")):
            sources |= deps
    return sources


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="railmetry")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-sources", help="probe every upstream source (read-only)")
    sub.add_parser("migrate", help="apply SQL migrations")
    r = sub.add_parser("refresh", help="download sources into Postgres")
    r.add_argument("--source", action="append", choices=[*REGISTRY, "all"],
                   help="repeatable; default all")
    r.add_argument("--force", action="store_true", help="reload even if upstream unchanged")
    sub.add_parser("refresh-marts", help="rebuild mart.* views from clean.*")
    lk = sub.add_parser("link-fars-fra", help="FARS<->FRA record-linkage study")
    lk.add_argument("--train-end", type=int, default=2019, help="last year used to estimate weights")
    lk.add_argument("--threshold", type=float, default=-2.0)
    sub.add_parser("match-track", help="assign accidents to rail lines and subdivisions")
    sub.add_parser("build-sections", help="subdivision shapes and typical train counts")
    snap = sub.add_parser("build-crossing-snapshots", help="build field-wise as-of crossing snapshots and churn audit")
    snap.add_argument("--all-origins", action="store_true", help="include all 11 historical cutoffs (2002-2025) for rolling backtests")
    sub.add_parser("run-allocator", help="run crossing safety capital allocator (HiGHS MIP + EB + MC stability)")
    rb = sub.add_parser("run-rolling-backtest", help="run 16-yr multi-origin and 10-yr allocator backtests")
    rb.add_argument("--manifest", required=True, help="manifest.json written by r/railmetry/scripts/fit_rolling_origins.R")
    sub.add_parser("run-feasibility", help="fit historical closure propensity, two-stage MIP, and dollar incentive gap")
    sub.add_parser("status", help="show last refresh per source")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if a.cmd == "check-sources":
        sys.exit(1 if check_sources.run() else 0)

    with db.connect() as conn:
        if a.cmd == "migrate":
            print("applied:", db.migrate(conn) or "nothing to do")
        elif a.cmd == "refresh":
            db.migrate(conn)
            names = DEFAULT if not a.source or "all" in a.source else a.source
            failed = 0
            loaded: set[str] = set()
            for n in names:
                try:
                    res = REGISTRY[n].refresh(conn, force=a.force)
                    if res.status == "loaded":
                        loaded.add(n)
                    print(f"{res.status:8} {n}: {res.rows} rows (upstream {res.version})")
                except Exception as e:
                    failed += 1
                    print(f"FAILED   {n}: {type(e).__name__}: {e}")
            steps = derived_steps(names)
            if "marts" in steps:
                mart_sources = (loaded & DERIVED["marts"]) | _unpopulated_mart_sources(conn)
                if a.force or mart_sources:
                    db.refresh_marts(conn, sources=None if a.force else mart_sources)
            for step, label, run in (
                ("linkage", "linkage", lambda: f"{linkage.run(conn, report=logging.info)} links"),
                ("track", "track match", lambda: f"{trackmatch.run(conn)} accidents"),
                ("crossing_snapshots", "crossing snapshots",
                 lambda: f"{crossings.build_snapshots(conn)}; {len(crossings.run_churn_audit(conn))} fields audited"),
            ):
                if step not in steps:
                    continue
                if not a.force and not (loaded & DERIVED[step]) and not _table_empty(conn, DERIVED_TARGET[step]):
                    print(f"skipped  {label}: upstream unchanged")
                    continue
                try:
                    print(f"ok       {label}: {run()}")
                except NotReady as e:        # input not loaded: not a refresh failure
                    conn.rollback()
                    print(f"SKIPPED  {label}: {e}")
                except Exception as e:
                    conn.rollback()
                    failed += 1
                    print(f"FAILED   {label}: {type(e).__name__}: {e}")
            if not a.source or "all" in a.source:
                try:
                    if a.force or (loaded & {"narn_lines", "fra_crossing_inventory"}) or _table_empty(conn, "mart.subdivision"):
                        print(f"ok       subdivisions: {sections.build(conn)}")
                    res = REGISTRY["nws_forecast"].refresh(conn)
                    print(f"{res.status:8} nws_forecast: {res.rows} cells")
                except NotReady as e:
                    conn.rollback()
                    print(f"SKIPPED  weather watch: {e}")
                except Exception as e:
                    conn.rollback()
                    failed += 1
                    print(f"FAILED   weather watch: {type(e).__name__}: {e}")
            sys.exit(1 if failed else 0)
        elif a.cmd == "refresh-marts":
            print("refreshed:", db.refresh_marts(conn))
        elif a.cmd == "link-fars-fra":
            db.migrate(conn)
            n = linkage.run(conn, a.train_end, a.threshold)
            print(f"wrote {n} links at threshold {a.threshold}")
        elif a.cmd == "match-track":
            db.migrate(conn)
            print(f"matched {trackmatch.run(conn)} accidents to rail lines")
        elif a.cmd == "build-sections":
            db.migrate(conn)
            print(f"built {sections.build(conn)} subdivisions")
        elif a.cmd == "build-crossing-snapshots":
            db.migrate(conn)
            cutoffs = (*crossings.ROLLING_CUTOFFS, crossings.CURRENT_SENTINEL) if a.all_origins else (*crossings.DEFAULT_CUTOFFS, crossings.CURRENT_SENTINEL)
            counts = crossings.build_snapshots(conn, cutoffs=cutoffs)
            print("snapshots:", {str(k): v for k, v in counts.items()})
            rows = crossings.run_churn_audit(conn)
            cli_reports.print_churn_audit(rows)
        elif a.cmd == "run-allocator":
            db.migrate(conn)
            cli_reports.print_allocator_report(allocator.run_allocator(conn))
        elif a.cmd == "run-rolling-backtest":
            db.migrate(conn)
            cli_reports.print_rolling_backtest_report(allocator.run_rolling_backtest(conn, a.manifest))
        elif a.cmd == "run-feasibility":
            db.migrate(conn)
            cli_reports.print_feasibility_report(feasibility.run_closure_feasibility(conn))
        elif a.cmd == "status":
            q = ("SELECT DISTINCT ON (source) source,status,row_count,left(source_version,40),fetched_at,detail "
                 "FROM public.refresh_log ORDER BY source, id DESC")
            for row in conn.execute(q):
                print(*row, sep="  ")
