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

    # Verify (1 - CMF) ordering: closure (CMF=0 -> 100%) > gates_passive (CMF=0.22 -> 78%) > fls (CMF=0.50 -> 50%)
    ben_0 = {c: b for i, c, _, b in opts if i == 0}
    assert ben_0["closure"] > ben_0["gates_passive"] > ben_0["fls"]
    assert ben_0["closure"] == pytest.approx(0.5 * 1.0 * allocator.pv_factor())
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
