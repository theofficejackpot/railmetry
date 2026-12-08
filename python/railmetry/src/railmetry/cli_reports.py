"""Console report printers for railmetry CLI analytics subcommands."""
from __future__ import annotations


def print_churn_audit(rows: list[dict]) -> None:
    for row in rows:
        c0 = f"{100*row['churn_no']:.1f}%" if row["churn_no"] is not None else "n/a"
        c1 = f"{100*row['churn_yes']:.1f}%" if row["churn_yes"] is not None else "n/a"
        rat = f"{row['ratio']:.2f}x" if row["ratio"] is not None else "n/a"
        print(f"  {row['field']:20s}  no_crash={c0:>6} (n={row['n_rev_no']})  after_crash={c1:>6} (n={row['n_rev_yes']})  ratio={rat}")


def print_allocator_report(s: dict) -> None:
    print(f"Persisted crossing_allocator run_id={s['run_id']} ({s['n_crossings']:,} crossings, "
          f"{s['closure_eligible_crossings']:,} net-positive closure-eligible, {s['orphan_closure_pairs']:,} closure-guard pairs)")
    dv = s["diversion_summary"]
    print(f"\n=== Diverted-Traffic Closure Accounting ($100M, fitted beta_aadt={dv['beta_aadt_fitted']:.3f}) ===")
    print(f"  Closures: {dv['total_closures']} ({dv['closures_to_grade_sep']} to overpass/underpass, {dv['closures_to_at_grade']} to at-grade; "
          f"{dv['closures_passive']} passive, {dv['closures_active']} active)")
    print(f"  2022-2025 backtest: gross={dv['bt_gross']:.1f}, spillover=-{dv['bt_spillover_penalty']:.1f}, net={dv['bt_net']:.1f}")
    for row in dv["elasticity_sensitivity"]:
        print(f"    {row['scenario']:26s} | closures={row['closures']:3d} | BT gross={row['bt_gross']:5.1f} | spill=-{row['bt_spillover']:4.1f} | net={row['bt_net']:5.1f} ({row['bt_gain_vs_haz_pct']:+.1f}% vs HazRank)")
    print("\n=== Modeled 25-yr PV Frontier & ACTUAL 2022-2025 Backtest (Net of Diversion) ===")
    for f in s["frontier"]:
        print(f"  ${f['budget_m']:3d}M | 25yr MIP={f['mip_prevented']:6.1f} (NoClose={f['noc_prevented']:6.1f}) "
              f"vs HazRank={f['section130_prevented']:6.1f} ({f['mip_gain_vs_sec130_pct']:+.1f}% / {f['noc_gain_vs_sec130_pct']:+.1f}%) "
              f"|| BT(22-25) MIP={f['bt_mip']:5.1f} (NoClose={f['bt_noc']:5.1f}) vs HazRank={f['bt_sec130']:5.1f} "
              f"({f['bt_mip_gain_vs_sec130_pct']:+.1f}% / {f['bt_noc_gain_vs_sec130_pct']:+.1f}%)")
    print("\n=== $100M Treatment Mix ===")
    for m in s["treatment_mix"]:
        if m["budget_m"] == 100:
            print(f"  {m['treatment']:15s} | {m['crossings']:4d} xings | ${m['spend_m']:6.2f}M | 25yr={m['prevented']:6.1f} | BT(22-25)={m['bt_prevented']:5.1f}")
    st = s["stability"]
    print(f"\n=== Fixed-Portfolio Uncertainty & Paired Gain (${st['budget_m']}M, M={st['mc_draws']}) ===")
    print(f"  Fixed MIP 25-yr PV: point={st['fixed_pv_point']}, p05={st['fixed_pv_p05']}, p50={st['fixed_pv_p50']}, p95={st['fixed_pv_p95']}")
    print(f"  Paired 25-yr gain (MIP - HazRank): p50={st['paired_pv_gain_p50']} (p05-p95: {st['paired_pv_gain_p05']}..{st['paired_pv_gain_p95']})")
    print(f"  Paired 25-yr gain (NoClose - HazRank): p50={st['paired_noc_pv_gain_p50']} (p05-p95: {st['paired_noc_pv_gain_p05']}..{st['paired_noc_pv_gain_p95']})")
    print(f"  ACTUAL 2022-2025 Backtest ($100M): MIP={st['bt_mip_point']} | NoClose={st['bt_noc_point']} | HazRank={st['bt_sec130_point']} | ExpGates={st['bt_exp_point']}")
    print(f"    Paired CMF gain MIP vs HazRank: {st['bt_gain_pct_p50']:+.1f}% (p05-p95: {st['bt_gain_pct_p05']:+.1f}%..{st['bt_gain_pct_p95']:+.1f}%)")
    print(f"    Paired crossing bootstrap 95% CI (MIP - HazRank): [{st['bt_boot_diff_mip_lo']:+.1f}, {st['bt_boot_diff_mip_hi']:+.1f}] | (NoClose - HazRank): [{st['bt_boot_diff_noc_lo']:+.1f}, {st['bt_boot_diff_noc_hi']:+.1f}]")
    print(f"  Selection stability (>=90% scenarios): {st['selected_ge90pct']}/{st['headline_crossings']} ({st['selected_ge90pct_share']}%, {st['budget_share_ge90pct']}% of budget)")


def print_rolling_backtest_report(s: dict) -> None:
    print(f"Persisted rolling_backtest_v1 run_id={s['run_id']}")
    print("\n=== 16-Year 4-Origin Rolling Backtest ($100M each, net of diverted traffic) ===")
    for o in s["origins"]:
        print(f"  {o['test_window']} (inc={o['inc_test']:5d}) | MIP={o['bt_mip']:5.1f} (gross={o['bt_mip_gross']:5.1f}, spill=-{o['bt_spillover']:4.1f}, {o['gain_mip_pct']:+5.1f}%, CI [{o['boot_mip_lo']:+5.1f},{o['boot_mip_hi']:+5.1f}]) "
              f"| NoClose={o['bt_noc']:5.1f} ({o['gain_noc_pct']:+5.1f}%, CI [{o['boot_noc_lo']:+5.1f},{o['boot_noc_hi']:+5.1f}]) "
              f"| HazRank={o['bt_sec130']:5.1f} | Exp={o['bt_exp']:5.1f} | closed={o['real_closed_later']} upg={o['real_upgraded_later']}")
    p = s["pooled_16yr"]
    print(f"  POOLED 16-YR (inc={p['total_test_collisions']:,}) | MIP={p['bt_mip']:.1f} (gross={p['bt_mip_gross']:.1f}, spill=-{p['bt_spillover']:.1f}, {p['gain_mip_pct']:+.1f}%, CMF p05-p95 {p['cmf_gain_mip_pct_p05']:+.1f}..{p['cmf_gain_mip_pct_p95']:+.1f}%, boot [{p['boot_diff_mip_lo']:+.1f},{p['boot_diff_mip_hi']:+.1f}]) "
          f"| NoClose={p['bt_noc']:.1f} ({p['gain_noc_pct']:+.1f}%, boot [{p['boot_diff_noc_lo']:+.1f},{p['boot_diff_noc_hi']:+.1f}]) | HazRank={p['bt_sec130']:.1f}")
    v09 = p["origin_2009_to_2021"]
    print(f"  2009 closure picks by 2021: {v09['closure_picks_closed_by_2021']}/{v09['closure_picks_n']} closed ({v09['closure_pick_close_rate_pct']:.2f}% vs {v09['nonpick_elig_close_rate_pct']:.2f}% non-picked eligible = {v09['closure_rate_lift']:.2f}x lift; {v09['closure_picks_upgraded_by_2021']} true upgrades)")
    l10 = s["long_10yr"]
    print(f"\n=== 10-Year Long-Horizon Backtest (2015-12-31 -> 2016-2025, inc={l10['inc_test']:,}, $100M) ===")
    print(f"  CUMULATIVE 10-YR | MIP={l10['cum_mip']:.1f} (gross={l10['cum_mip_gross']:.1f}, spill=-{l10['cum_spillover']:.1f}, {l10['gain_mip_pct']:+.1f}%, boot [{l10['boot_diff_mip_lo']:+.1f},{l10['boot_diff_mip_hi']:+.1f}]) "
          f"| NoClose={l10['cum_noc']:.1f} ({l10['gain_noc_pct']:+.1f}%, boot [{l10['boot_diff_noc_lo']:+.1f},{l10['boot_diff_noc_hi']:+.1f}]) | HazRank={l10['cum_sec130']:.1f} | Exp={l10['cum_exp']:.1f}")
    print(f"  2015 closure picks by 2025: {l10['closure_picks_closed_later']}/{l10['closure_picks_n']} closed ({l10['closure_pick_close_rate_pct']:.2f}% vs {l10['nonpick_elig_close_rate_pct']:.2f}% non-picked eligible = {l10['closure_rate_lift']:.2f}x lift; MIP true upgrades={l10['real_upgraded_later']} vs HazRank={l10['sec130_real_upgraded_later']})")


def print_feasibility_report(s: dict) -> None:
    print(f"Persisted closure_feasibility_v1 run_id={s['run_id']} "
          f"(AUC train={s['auc_train']:.3f}, test_all={s['auc_test_all']:.3f}, test_elig={s['auc_test_eligible']:.3f})")
    print("\n=== Top Historical Closure-Propensity Drivers (2015-2021) ===")
    for r in s["odds_ratios"][:10]:
        print(f"  {r['label']:34s} | {r['unit']:32s} | OR={r['odds_ratio']:5.2f} | std={r['std_effect']:+.3f}")
    print("\n=== Held-Out 2022-2025 Closure Rate by Propensity Quintile (Eligible Pool) ===")
    for q in s["quintiles_eligible"]:
        print(f"  {q['label']:14s} | n={q['n']:5d} | closed={q['closed_actual']:3d} ({q['obs_rate_pct']:5.2f}%, {q['lift_vs_avg']:.2f}x avg)")
    print(f"\n=== Safety vs. Historical Closure Propensity ($100M, HazRank={s['bt_haz_baseline']:.1f}) ===")
    for p in [*s["pareto_curve"], *s["weighted_models"]]:
        extra = f" (exp_cl={p['expected_closures']:.1f})" if p.get("kind") == "two_stage" else ""
        print(f"  {p['label']:54s} | cl={p['closures']:3d}{extra:15s} | BT={p['bt_net']:5.1f} ({p['gain_vs_haz_pct']:+5.1f}%, CI [{p['boot_lo']:+5.1f},{p['boot_hi']:+5.1f}]) "
              f"| mean_pct={p['mean_feas_percentile']:5.1f} | real_22_25_cl={p['real_2022_2025_closed']:2d} ({p['real_2022_2025_close_rate_pct']:4.2f}%, {p['real_close_lift_vs_elig']:.2f}x)")
    v = s["valuation"]
    g = s["policy_gap"]
    print(f"\n=== USDOT 2024 Dollar Valuation (Uniform ${v['cost_per_collision_m']:.2f}M/collision; VSL-only ${v['cost_per_collision_vsl_only_m']:.2f}M) ===")
    for sb in v["by_speed_band"]:
        print(f"  Speed {sb['speed_band']:9s} (n={sb['n_incidents']:4d}): ${sb['cost_per_collision_m']:.2f}M [${sb['cost_ci_lo_m']:.2f}M, ${sb['cost_ci_hi_m']:.2f}M] (killed={sb['mean_killed']:.4f}, inj={sb['mean_injured']:.4f})")
    print(f"  Unconstrained vs. Propensity-Weighted gap: {g['gap_uncon_vs_prop_weighted']:.1f} collisions = ${g['gap_uncon_vs_prop_weighted_usd_m']:.1f}M uniform | ${g['gap_uncon_vs_prop_weighted_speed_usd_m']:.1f}M (joint 95% CI [${g['gap_uncon_vs_prop_weighted_joint_ci_lo_m']:.1f}M, ${g['gap_uncon_vs_prop_weighted_joint_ci_hi_m']:.1f}M]) speed-adjusted (~${g['usd_per_hard_closure_k']:,}K [${g['usd_per_hard_closure_ci_lo_k']:,}K, ${g['usd_per_hard_closure_ci_hi_k']:,}K] per hard closure)")
    print(f"  Expected fatalities gap (4-yr):            {g['gap_uncon_vs_prop_weighted_lives_uniform']:.1f} uniform | {g['gap_uncon_vs_prop_weighted_lives_speed']:.1f} speed-adjusted (joint 95% CI [{g['gap_uncon_vs_prop_weighted_lives_ci_lo']:.1f}, {g['gap_uncon_vs_prop_weighted_lives_ci_hi']:.1f}]) | vs. easiest-25%: {g['gap_uncon_vs_easiest25_lives_speed']:.1f} [{g['gap_uncon_vs_easiest25_lives_ci_lo']:.1f}, {g['gap_uncon_vs_easiest25_lives_ci_hi']:.1f}]")
    print(f"  Unconstrained vs. Easiest-25% gap:         {g['gap_uncon_vs_easiest25']:.1f} collisions = ${g['gap_uncon_vs_easiest25_usd_m']:.1f}M uniform | ${g['gap_uncon_vs_easiest25_speed_usd_m']:.1f}M (joint 95% CI [${g['gap_uncon_vs_easiest25_joint_ci_lo_m']:.1f}M, ${g['gap_uncon_vs_easiest25_joint_ci_hi_m']:.1f}M]) speed-adjusted")
    print("\n=== Top States by Hard-to-Close Incentive Gap (Aggregate Only) ===")
    for st in s["state_gap_summary"][:8]:
        print(f"  {st['state']:16s} | hard_dropped={st['hard_closures_dropped']:2d} | hard_usd=${st['hard_closures_usd_m']:5.1f}M | net_gap_usd=${st['net_gap_usd_m']:+5.1f}M | lives={st['net_gap_lives']:+.2f}")
    sv = s["severity_objective_variant"]
    print(f"\n=== Severity-Weighted (Dollar / Lives-Saved) MIP Variant ($100M) ===")
    print(f"  Overlap with collision-count MIP: {sv['crossing_overlap_with_col_mip_pct']:.1f}% | Mean timetable speed: {sv['sev_mip_mean_speed_mph']:.1f} mph vs. {sv['col_mip_mean_speed_mph']:.1f} mph")
    print(f"  2022-2025 avoided crash dollars:  ${sv['bt_usd_speed_m']:.1f}M vs. ${sv['col_mip_bt_usd_speed_m']:.1f}M collision-MIP ({sv['usd_gain_vs_col_mip_pct']:+.1f}%, joint CI [${sv['usd_gain_vs_col_joint_lo_m']:+.1f}M, ${sv['usd_gain_vs_col_joint_hi_m']:+.1f}M]) vs. ${sv['bt_haz_usd_speed_m']:.1f}M HazRank ({sv['usd_gain_vs_haz_pct']:+.1f}%, joint CI [{sv['usd_gain_vs_haz_joint_pct_lo']:+.1f}%, {sv['usd_gain_vs_haz_joint_pct_hi']:+.1f}%])")
