import argparse
import logging
import sys

from railmetry import allocator, check_sources, crossings, db, linkage, sections, trackmatch
from railmetry.sources import DEFAULT, REGISTRY
from railmetry.sources.base import NotReady

# Derived step -> the sources it is built from. A refresh runs a step only if one of them was asked for.
DERIVED = {
    "marts": {"fra_accidents", "fra_crossing_incidents", "fra_crossing_inventory", "fars_crashes"},
    "linkage": {"fra_crossing_incidents", "fra_crossing_inventory", "fars_crashes"},
    "track": {"fra_accidents", "narn_lines"},
    "crossing_snapshots": {"fra_crossing_inventory", "fra_crossing_history"},
}


def derived_steps(names) -> list[str]:
    return [step for step, inputs in DERIVED.items() if inputs & set(names)]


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
    lk.add_argument("--threshold", type=float, default=0.0)
    sub.add_parser("match-track", help="assign accidents to rail lines and subdivisions")
    sub.add_parser("build-sections", help="subdivision shapes and typical train counts")
    sub.add_parser("build-crossing-snapshots", help="build field-wise as-of crossing snapshots and churn audit")
    sub.add_parser("run-allocator", help="run crossing safety capital allocator (HiGHS MIP + EB + MC stability)")
    rb = sub.add_parser("run-rolling-backtest", help="run 16-yr multi-origin and 10-yr allocator backtests")
    rb.add_argument("--manifest", required=True, help="manifest.json written by r/railmetry/scripts/fit_rolling_origins.R")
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
            for n in names:
                try:
                    res = REGISTRY[n].refresh(conn, force=a.force)
                    print(f"{res.status:8} {n}: {res.rows} rows (upstream {res.version})")
                except Exception as e:
                    failed += 1
                    print(f"FAILED   {n}: {type(e).__name__}: {e}")
            steps = derived_steps(names)
            if "marts" in steps:
                db.refresh_marts(conn)
            for step, label, run in (
                ("linkage", "linkage", lambda: f"{linkage.run(conn, report=logging.info)} links"),
                ("track", "track match", lambda: f"{trackmatch.run(conn)} accidents"),
                ("crossing_snapshots", "crossing snapshots",
                 lambda: f"{crossings.build_snapshots(conn)}; {len(crossings.run_churn_audit(conn))} fields audited"),
            ):
                if step not in steps:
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
            counts = crossings.build_snapshots(conn)
            print("snapshots:", {str(k): v for k, v in counts.items()})
            rows = crossings.run_churn_audit(conn)
            for row in rows:
                c0 = f"{100*row['churn_no']:.1f}%" if row["churn_no"] is not None else "n/a"
                c1 = f"{100*row['churn_yes']:.1f}%" if row["churn_yes"] is not None else "n/a"
                rat = f"{row['ratio']:.2f}x" if row["ratio"] is not None else "n/a"
                print(f"  {row['field']:20s}  no_crash={c0:>6} (n={row['n_rev_no']})  after_crash={c1:>6} (n={row['n_rev_yes']})  ratio={rat}")
        elif a.cmd == "run-allocator":
            db.migrate(conn)
            s = allocator.run_allocator(conn)
            print(f"Persisted crossing_allocator run_id={s['run_id']} ({s['n_crossings']:,} crossings, "
                  f"{s['closure_eligible_crossings']:,} closure-eligible, {s['orphan_closure_pairs']:,} isolated pairs)")
            print("\n=== Modeled 25-yr PV Frontier & ACTUAL 2022-2025 Backtest ===")
            for f in s["frontier"]:
                print(f"  ${f['budget_m']:3d}M | 25yr MIP={f['mip_prevented']:6.1f} (NoClose={f['noc_prevented']:6.1f}) "
                      f"vs Sec130={f['section130_prevented']:6.1f} (+{f['mip_gain_vs_sec130_pct']:.1f}% / +{f['noc_gain_vs_sec130_pct']:.1f}%) "
                      f"|| BT(22-25) MIP={f['bt_mip']:5.1f} (NoClose={f['bt_noc']:5.1f}) vs Sec130={f['bt_sec130']:5.1f} "
                      f"(+{f['bt_mip_gain_vs_sec130_pct']:.1f}% / +{f['bt_noc_gain_vs_sec130_pct']:.1f}%)")
            print("\n=== $100M Treatment Mix ===")
            for m in s["treatment_mix"]:
                if m["budget_m"] == 100:
                    print(f"  {m['treatment']:15s} | {m['crossings']:4d} xings | ${m['spend_m']:6.2f}M | 25yr={m['prevented']:6.1f} | BT(22-25)={m['bt_prevented']:5.1f}")
            st = s["stability"]
            print(f"\n=== Fixed-Portfolio Uncertainty & Paired Gain (${st['budget_m']}M, M={st['mc_draws']}) ===")
            print(f"  Fixed MIP 25-yr PV: point={st['fixed_pv_point']}, p05={st['fixed_pv_p05']}, p50={st['fixed_pv_p50']}, p95={st['fixed_pv_p95']}")
            print(f"  Paired 25-yr gain (MIP - Sec130): p50={st['paired_pv_gain_p50']} (p05-p95: {st['paired_pv_gain_p05']}..{st['paired_pv_gain_p95']})")
            print(f"  Paired 25-yr gain (NoClose - Sec130): p50={st['paired_noc_pv_gain_p50']} (p05-p95: {st['paired_noc_pv_gain_p05']}..{st['paired_noc_pv_gain_p95']})")
            print(f"  ACTUAL 2022-2025 Backtest ($100M): MIP={st['bt_mip_point']} | NoClose={st['bt_noc_point']} | Sec130={st['bt_sec130_point']} | ExpGates={st['bt_exp_point']}")
            print(f"    Paired CMF gain MIP vs Sec130: +{st['bt_gain_pct_p50']}% (p05-p95: +{st['bt_gain_pct_p05']}%..+{st['bt_gain_pct_p95']}%) | +{st['bt_gain_cmf_p50']} ({st['bt_gain_cmf_p05']}..{st['bt_gain_cmf_p95']})")
            print(f"    Paired CMF gain NoClose vs Sec130: +{st['bt_noc_gain_pct_p50']}% (p05-p95: +{st['bt_noc_gain_pct_p05']}%..+{st['bt_noc_gain_pct_p95']}%)")
            print(f"    Paired crossing bootstrap 95% CI (MIP - Sec130): [{st['bt_boot_diff_mip_lo']}, {st['bt_boot_diff_mip_hi']}] | (NoClose - Sec130): [{st['bt_boot_diff_noc_lo']}, {st['bt_boot_diff_noc_hi']}]")
            print(f"  Selection stability (>=90% scenarios): {st['selected_ge90pct']}/{st['headline_crossings']} ({st['selected_ge90pct_share']}%, {st['budget_share_ge90pct']}% of budget)")
        elif a.cmd == "run-rolling-backtest":
            db.migrate(conn)
            s = allocator.run_rolling_backtest(conn, a.manifest)
            print(f"Persisted rolling_backtest_v1 run_id={s['run_id']}")
            print("\n=== 16-Year 4-Origin Rolling Backtest ($100M each, 4-yr realized windows) ===")
            for o in s["origins"]:
                print(f"  {o['test_window']} (inc={o['inc_test']:5d}) | MIP={o['bt_mip']:5.1f} (+{o['gain_mip_pct']:4.1f}%, CI [{o['boot_mip_lo']:+5.1f},{o['boot_mip_hi']:+5.1f}]) "
                      f"| NoClose={o['bt_noc']:5.1f} ({o['gain_noc_pct']:+5.1f}%, CI [{o['boot_noc_lo']:+5.1f},{o['boot_noc_hi']:+5.1f}]) "
                      f"| Sec130={o['bt_sec130']:5.1f} | Exp={o['bt_exp']:5.1f} | later_closed={o['real_closed_later']} wd_chg={o['real_wd_changed_later']}")
            p = s["pooled_16yr"]
            print(f"  POOLED 16-YR (inc={p['total_test_collisions']:,}) | MIP={p['bt_mip']:.1f} (+{p['gain_mip_pct']:.1f}%, CMF p05-p95 +{p['cmf_gain_mip_pct_p05']}..+{p['cmf_gain_mip_pct_p95']}%, boot [{p['boot_diff_mip_lo']:+.1f},{p['boot_diff_mip_hi']:+.1f}]) "
                  f"| NoClose={p['bt_noc']:.1f} ({p['gain_noc_pct']:+.1f}%, boot [{p['boot_diff_noc_lo']:+.1f},{p['boot_diff_noc_hi']:+.1f}]) | Sec130={p['bt_sec130']:.1f}")
            l10 = s["long_10yr"]
            print(f"\n=== 10-Year Long-Horizon Backtest (2015-12-31 -> 2016-2025, inc={l10['inc_test']:,}, $100M) ===")
            print(f"  CUMULATIVE 10-YR | MIP={l10['cum_mip']:.1f} (+{l10['gain_mip_pct']:.1f}%, boot [{l10['boot_diff_mip_lo']:+.1f},{l10['boot_diff_mip_hi']:+.1f}]) "
                  f"| NoClose={l10['cum_noc']:.1f} ({l10['gain_noc_pct']:+.1f}%, boot [{l10['boot_diff_noc_lo']:+.1f},{l10['boot_diff_noc_hi']:+.1f}]) "
                  f"| Sec130={l10['cum_sec130']:.1f} | Exp={l10['cum_exp']:.1f} | real_closed={l10['real_closed_later']} wd_chg={l10['real_wd_changed_later']}")
        elif a.cmd == "status":
            q = ("SELECT DISTINCT ON (source) source,status,row_count,left(source_version,40),fetched_at,detail "
                 "FROM public.refresh_log ORDER BY source, id DESC")
            for row in conn.execute(q):
                print(*row, sep="  ")
