"""Tests for Crossing Safety Capital Allocator (EB shrinkage, MCKP MIP vs greedy, no-orphan guard)."""
import numpy as np
import pytest

from railmetry import allocator


def test_empirical_bayes_shrinkage_weights_history_more_at_high_prior():
    # Low-exposure crossing stays near NB prior; high-exposure crossing moves toward observed history
    pred_nb = np.array([0.01, 1.0, -0.5])
    y_train = np.array([1.0, 14.0, 0.0])  # 1/7=0.143/yr vs 14/7=2.0/yr
    eb = allocator.empirical_bayes_rate(pred_nb, y_train, theta=0.5, train_years=7)
    # Exact Gamma-Poisson EB formula: w = 1 / (1 + 7*pred/0.5)
    assert eb[0] == pytest.approx(0.026315789, rel=1e-4)
    assert eb[1] == pytest.approx(1.933333333, rel=1e-4)
    # Negative NB prior is clamped to 0.0 (never negative rate)
    assert eb[2] == pytest.approx(0.0)


def test_objective_uses_one_minus_cmf_and_respects_multiple_choice_and_orphan_pairs():
    # Two identical low-AADT passive crossings 0.2 mi apart (mutually nearest neighbors!)
    lat = np.array([41.000, 41.0029])  # ~0.20 mi apart
    lon = np.array([-87.000, -87.000])
    nn_mi, nn_idx = allocator.nearest_neighbor_miles(lat, lon)
    assert nn_mi[0] < 0.5 and nn_idx[0] == 1 and nn_idx[1] == 0

    lam = np.array([0.5, 0.5])
    wd = ["Crossbucks", "Crossbucks"]
    near = ["No", "No"]
    aadt = np.array([200.0, 200.0])

    opts, pairs = allocator.build_options(lam, wd, near, aadt, nn_mi, nn_idx)
    assert pairs == [(0, 1)]

    # Verify (1 - CMF) ordering and diverted-traffic spillover subtraction on at-grade diversion
    ben_0 = {c: b for i, c, _, b in opts if i == 0}
    expected_spill = ((1.0 + 200.0 + 200.0) / (1.0 + 200.0)) ** allocator.DEFAULT_BETA_AADT - 1.0
    assert ben_0["closure"] > ben_0["gates_passive"] > ben_0["fls"]
    assert ben_0["closure"] == pytest.approx((0.5 - 0.5 * expected_spill) * allocator.pv_factor())
    assert ben_0["gates_passive"] == pytest.approx(0.5 * 0.78 * allocator.pv_factor())

    # With $250K budget: could afford both closures ($100K each), MUST close at most one due to orphan guard!
    mip_ch, mip_cost, mip_ben = allocator.solve_mckp_mip(opts, 250.0, pairs)
    assert sum(1 for c in mip_ch.values() if c == "closure") == 1
    assert mip_cost <= 250.0 + 1e-6

    # Greedy must also obey the orphan guard and be <= MIP optimal objective
    gr_ch, gr_cost, gr_ben = allocator.solve_mckp_greedy(opts, 250.0, pairs)
    assert sum(1 for c in gr_ch.values() if c == "closure") <= 1
    assert gr_ben <= mip_ben + 1e-6


def test_mip_beats_or_matches_greedy_and_never_exceeds_budget():
    rng = np.random.default_rng(7)
    n = 60
    lat = 40.0 + rng.uniform(0, 5, n)
    lon = -90.0 + rng.uniform(0, 5, n)
    nn_mi, nn_idx = allocator.nearest_neighbor_miles(lat, lon)
    lam = rng.gamma(0.5, 0.2, n)
    wd = rng.choice(["Crossbucks", "Flashing lights", "All other Gates"], n).tolist()
    near = rng.choice(["Yes", "No"], n).tolist()
    aadt = rng.uniform(100, 5000, n)

    opts, pairs = allocator.build_options(lam, wd, near, aadt, nn_mi, nn_idx)
    budget = 2500.0
    mip_ch, mip_cost, mip_ben = allocator.solve_mckp_mip(opts, budget, pairs)
    gr_ch, gr_cost, gr_ben = allocator.solve_mckp_greedy(opts, budget, pairs)
    assert mip_cost <= budget + 1e-6
    assert gr_cost <= budget + 1e-6
    assert mip_ben >= gr_ben - 1e-6
    # Verify multiple-choice constraint (sum x_{i,k} <= 1) via exact cost & benefit conservation:
    # if MIP selected two options for one crossing, mip_cost/mip_ben would exceed chosen dict sums.
    opt_map = {(i, c): (cost, ben) for i, c, cost, ben in opts}
    assert mip_cost == pytest.approx(sum(opt_map[(i, c)][0] for i, c in mip_ch.items()))
    assert mip_ben == pytest.approx(sum(opt_map[(i, c)][1] for i, c in mip_ch.items()))


def test_calibration_and_usdot_hazard_score_are_clean():
    import warnings
    pred = np.linspace(0.01, 0.5, 200)
    y = np.zeros(200)
    y[-20:] = 2.0
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cal = allocator.compute_calibration(pred, y, test_years=4)
    assert caught == []
    assert len(cal["deciles"]) == 10
    assert cal["capture"]["top10"] == pytest.approx(100.0)

    hz = allocator.usdot_style_hazard_score(
        np.array([10.0, 10.0]), np.array([1000.0, 1000.0]),
        ["Crossbucks", "All other Gates"], np.array([2.0, 0.0]),
    )
    assert hz[0] > hz[1]


def test_no_closure_ablation_and_eval_portfolio():
    lat = np.array([41.000, 41.002])
    lon = np.array([-87.000, -87.000])
    nn_mi, nn_idx = allocator.nearest_neighbor_miles(lat, lon)
    lam = np.array([0.5, 0.4])
    wd = ["Crossbucks", "Crossbucks"]
    near = ["No", "No"]
    aadt = np.array([150.0, 150.0])

    opts_noc, pairs_noc = allocator.build_options(lam, wd, near, aadt, nn_mi, nn_idx, allow_closure=False)
    assert pairs_noc == []
    assert all(c != "closure" for _, c, _, _ in opts_noc)

    y_actual = np.array([3.0, 2.0])
    cmfs = {"gates_passive": 0.22, "fls": 0.50}
    chosen = {0: "gates_passive", 1: "fls"}
    # 3*(1-0.22) + 2*(1-0.50) = 2.34 + 1.00 = 3.34
    assert allocator.eval_portfolio(chosen, y_actual, cmfs) == pytest.approx(3.34)


def test_diverted_traffic_grade_sep_zero_penalty_and_net_negative_rejection():
    # Crossing 0 (low risk 0.05) next to high-risk crossing 1 (2.0) at 0.2 mi -> closing 0 adds >0.05 risk to 1!
    # Crossing 2 (risk 0.5) next to a grade-separated overpass at 0.1 mi -> zero spillover penalty!
    lat = np.array([41.000, 41.0029, 42.000])
    lon = np.array([-87.000, -87.000, -87.000])
    gs_lat = np.array([42.0014])  # ~0.1 mi from crossing 2
    gs_lon = np.array([-87.000])

    alt_mi, alt_idx, alt_is_gs = allocator.find_nearest_alternate(lat, lon, gs_lat, gs_lon)
    assert not alt_is_gs[0] and alt_idx[0] == 1
    assert alt_is_gs[2] and alt_idx[2] == -1 and alt_mi[2] < 0.2

    lam = np.array([0.05, 2.0, 0.5])
    wd = ["Crossbucks", "Crossbucks", "Four Quad (full barrier) Gates"]
    near = ["No", "No", "Yes"]
    aadt = np.array([300.0, 300.0, 200.0])

    opts, _ = allocator.build_options(
        lam, wd, near, aadt, alt_mi, alt_idx, alt_is_grade_sep=alt_is_gs, beta_aadt=0.25,
    )
    opt_map = {(i, c): b for i, c, _, b in opts}
    # Closing crossing 0 diverts 300 cars onto crossing 1 (lam=2.0): spillover ~ 2.0 * (2^0.25 - 1) ~ 0.378 > 0.05 -> rejected!
    assert (0, "closure") not in opt_map
    # Crossing 2 diverts to overpass -> exact 100% benefit with zero penalty, AND 4-quad near hwy gets preemption
    assert opt_map[(2, "closure")] == pytest.approx(0.5 * allocator.pv_factor())
    assert (2, "preemption") in opt_map

    # Verify eval_portfolio and portfolio_crossing_vector match exactly with spill_map
    spill = allocator.closure_spillover_map(aadt, alt_idx, alt_is_gs, beta_aadt=0.25)
    y_te = np.array([1.0, 4.0, 3.0])
    chosen = {1: "closure", 2: "closure"}
    cmfs = {"closure": 0.0}
    ev = allocator.eval_portfolio(chosen, y_te, cmfs, 1.0, spill_map=spill)
    vec = allocator.portfolio_crossing_vector(3, chosen, y_te, cmfs, spill_map=spill)
    assert float(np.sum(vec)) == pytest.approx(ev)
    assert ev < 4.0 + 3.0  # crossing 1's spillover onto crossing 0 reduced net prevented


def test_directed_chain_closure_guard_and_edge_cases():
    # 3-crossing chain: A(0) --0.4mi-- B(1) --0.25mi-- C(2):
    # A's nearest is B, B's nearest is C, C's nearest is B. Guard must block (0,1) AND (1,2)!
    lat = np.array([41.0000, 41.0058, 41.0094])
    lon = np.array([-87.0, -87.0, -87.0])
    alt_mi, alt_idx, alt_is_gs = allocator.find_nearest_alternate(lat, lon)
    assert list(alt_idx) == [1, 2, 1]
    lam = np.array([0.8, 0.9, 0.4])
    opts, pairs = allocator.build_options(
        lam, ["Crossbucks"] * 3, ["No"] * 3, np.array([200.0] * 3), alt_mi, alt_idx, alt_is_grade_sep=alt_is_gs,
    )
    assert (0, 1) in pairs and (1, 2) in pairs
    mip_ch, _, _ = allocator.solve_mckp_mip(opts, 300.0, pairs)
    # Cannot close both A and B, nor both B and C
    assert not (mip_ch.get(0) == "closure" and mip_ch.get(1) == "closure")
    assert not (mip_ch.get(1) == "closure" and mip_ch.get(2) == "closure")

    # Duplicate coordinates must not return self-index; n < 2 and budget_k == 0 must not crash
    d_mi, d_idx, _ = allocator.find_nearest_alternate(np.array([41.0, 41.0]), np.array([-87.0, -87.0]))
    assert d_idx[0] == 1 and d_idx[1] == 0 and d_mi[0] == pytest.approx(0.0)
    m1, i1, g1 = allocator.find_nearest_alternate(np.array([41.0]), np.array([-87.0]))
    assert np.isinf(m1[0]) and i1[0] == -1 and not g1[0]
    assert allocator.usdot_style_hazard_score(np.array([]), np.array([]), [], np.array([])).size == 0
    assert allocator.solve_mckp_mip(opts, 0.0, pairs) == ({}, 0.0, 0.0)
    # Hazard-ranked gates baseline selects highest-ranked eligible crossing within budget
    ch_b, cost_b, _ = allocator.solve_rank_gates_baseline(np.array([1.0, 5.0, 2.0]), opts, 600.0)
    assert ch_b == {1: "gates_passive"} and cost_b <= 600.0 + 1e-6


def test_greedy_orphan_fallback_and_mip_prefilter_and_zero_benefit():
    # Regression 1: greedy must fall back to non-closure engineering upgrade when closure is blocked
    opts = [
        (0, "closure", 100.0, 20.0),
        (1, "closure", 100.0, 10.0),
        (1, "gates_passive", 400.0, 12.0),
        (1, "fls", 250.0, 8.0),
    ]
    gr_ch, gr_cost, gr_ben = allocator.solve_mckp_greedy(opts, 500.0, [(0, 1)])
    assert gr_ch == {0: "closure", 1: "gates_passive"}
    assert gr_cost == pytest.approx(500.0) and gr_ben == pytest.approx(32.0)

    # Regression 2: MIP must not crash when all options have ben <= 0
    assert allocator.solve_mckp_mip([(0, "fls", 100.0, 0.0)], 500.0) == ({}, 0.0, 0.0)

    # Regression 3: MIP pre-filter must keep cheaper filler items to hit exact knapsack optimum
    many_opts = [(i, "fls", 100.0, 10.0) for i in range(2000)] + [(2000, "closure", 50.0, 4.9)]
    mip_ch, mip_cost, mip_ben = allocator.solve_mckp_mip(many_opts, 150.0)
    assert mip_cost == pytest.approx(150.0) and mip_ben == pytest.approx(14.9)
    assert mip_ch.get(2000) == "closure"

    # Regression 4: sparse_multinomial_bootstrap matches mean, handles zero vectors, and returns float64
    rng = np.random.default_rng(99)
    v = np.zeros(5000)
    v[[10, 500, 4999]] = [2.0, -1.0, 4.0]
    v_int = np.zeros(5000, dtype=np.int64)
    v_int[[10, 500]] = [3, 1]
    draws = allocator.sparse_multinomial_bootstrap(rng, [v, np.zeros(5000), v_int], 5000, B=400)
    assert float(np.mean(draws[0])) == pytest.approx(5.0, abs=0.6)
    assert np.all(draws[1] == 0.0)
    assert all(d.dtype == np.float64 for d in draws)


def test_mip_prefilter_bucket_fillers_and_greedy_orphan_upgrade_fallback():
    # Regression 5: MIP pre-filter must not drop optimal intermediate-cost filler when a cheaper
    # item (closure=50) already sits in the top-2000 pool alongside fls=100 items
    opts = (
        [(0, "closure", 50.0, 10.0)]
        + [(i, "fls", 100.0, 10.0) for i in range(1, 2000)]
        + [(2000, "preemption", 75.0, 7.4)]
    )
    mip_ch, mip_cost, mip_ben = allocator.solve_mckp_mip(opts, 125.0)
    assert mip_ch == {0: "closure", 2000: "preemption"}
    assert mip_cost == pytest.approx(125.0)
    assert mip_ben == pytest.approx(17.4)

    # Regression 6: greedy orphan fallback must still upgrade from an already-chosen non-closure
    # option (e.g. preemption -> gates_4q) when preemption -> attempt:gates_4q is blocked
    opts_upg = [
        (0, "attempt:gates_4q", 250.0, 20.0),
        (1, "preemption", 200.0, 12.0),
        (1, "attempt:gates_4q", 350.0, 21.0),   # higher eff than gates_4q, blocked by partner 0
        (1, "gates_4q", 450.0, 20.0),           # dominated on full hull, valid non-closure upgrade
    ]
    gr_ch, gr_cost, gr_ben = allocator.solve_mckp_greedy(opts_upg, 700.0, [(0, 1)])
    assert gr_ch == {0: "attempt:gates_4q", 1: "gates_4q"}
    assert gr_cost == pytest.approx(700.0)
    assert gr_ben == pytest.approx(40.0)


def test_contracts_align_with_persisted_payload_keys():
    import ast
    from pathlib import Path
    from railmetry import contracts, feasibility

    def _dict_keys_in_func(module_path: str, func_name: str, var_name: str) -> set[str]:
        tree = ast.parse(Path(module_path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == func_name:
                for stmt in ast.walk(node):
                    if isinstance(stmt, ast.Assign):
                        if any(isinstance(t, ast.Name) and t.id == var_name for t in stmt.targets):
                            if isinstance(stmt.value, ast.Dict):
                                return {k.value for k in stmt.value.keys if isinstance(k, ast.Constant)}
        raise AssertionError(f"{var_name} dict literal not found in {func_name}")

    alloc_keys = _dict_keys_in_func(allocator.__file__, "run_allocator", "summary")
    assert set(contracts.AllocatorRunMetrics.__annotations__) == alloc_keys

    rolling_keys = _dict_keys_in_func(allocator.__file__, "run_rolling_backtest", "payload")
    assert set(contracts.RollingBacktestMetrics.__annotations__) == rolling_keys

    feas_keys = _dict_keys_in_func(feasibility.__file__, "run_closure_feasibility", "payload")
    assert set(contracts.ClosureFeasibilityMetrics.__annotations__) == feas_keys
