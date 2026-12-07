"""Tests for Crossing Safety Capital Allocator (EB shrinkage, MCKP MIP vs greedy, no-orphan guard)."""
import numpy as np
import pytest

from railmetry import allocator


def test_empirical_bayes_shrinkage_weights_history_more_at_high_prior():
    # Low-exposure crossing stays near NB prior; high-exposure crossing moves toward observed history
    pred_nb = np.array([0.01, 1.0])
    y_train = np.array([1.0, 14.0])  # 1/7=0.143/yr vs 14/7=2.0/yr
    eb = allocator.empirical_bayes_rate(pred_nb, y_train, theta=0.5, train_years=7)
    # Low prior (mu=0.07 << theta=0.5): weight w ~ 0.88 -> stays close to 0.01
    assert eb[0] < 0.04
    # High prior (mu=7.0 >> theta=0.5): weight w ~ 0.067 -> moves close to 2.0
    assert eb[1] > 1.85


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
    # Multiple-choice: each crossing appears at most once in chosen dict
    assert len(mip_ch) <= n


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
