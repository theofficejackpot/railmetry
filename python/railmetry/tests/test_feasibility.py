"""Tests for leak-free crossing closure-feasibility model and metrics."""
import numpy as np
import pytest

from railmetry import allocator, feasibility


def test_roc_auc_score_exact_and_tie_aware():
    assert feasibility.roc_auc_score(np.array([0, 0, 1, 1]), np.array([0.1, 0.2, 0.8, 0.9])) == pytest.approx(1.0)
    assert feasibility.roc_auc_score(np.array([0, 0, 1, 1]), np.array([0.9, 0.8, 0.2, 0.1])) == pytest.approx(0.0)
    assert feasibility.roc_auc_score(np.array([0, 1, 0, 1]), np.array([0.5, 0.5, 0.5, 0.5])) == pytest.approx(0.5)
    # 1 positive above 2 negatives, 1 positive tied with 1 negative => (2 + 1.5) / 4 = 0.875? Check:
    # scores [0.1(0), 0.5(0), 0.5(1), 0.9(1)] -> ranks [1, 2.5, 2.5, 4], sum_pos=6.5, (6.5 - 3)/4 = 0.875
    assert feasibility.roc_auc_score(np.array([0, 0, 1, 1]), np.array([0.1, 0.5, 0.5, 0.9])) == pytest.approx(0.875)
    # Single-class edge case returns 0.5 without crashing
    assert feasibility.roc_auc_score(np.array([0, 0, 0]), np.array([0.1, 0.2, 0.3])) == pytest.approx(0.5)


def test_fit_logistic_l2_recovers_signal_and_handles_constant_col():
    rng = np.random.default_rng(123)
    n = 1000
    x_aadt = rng.normal(0.0, 1.0, n)
    x_unpaved = rng.binomial(1, 0.3, n).astype(float)
    x_const = np.ones(n, dtype=float)
    logits = -1.5 - 1.2 * x_aadt + 1.5 * x_unpaved
    y = rng.binomial(1, 1.0 / (1.0 + np.exp(-logits)))

    X = np.column_stack([x_aadt, x_unpaved, x_const])
    m = feasibility.fit_logistic_l2(X, y, ("log_aadt", "unpaved", "const"))
    p = m.predict_proba(X)
    assert np.all(np.isfinite(p))
    assert m.coef_raw[0] < -0.8   # higher traffic -> lower closure probability
    assert m.coef_raw[1] > 0.9    # unpaved -> higher closure probability
    assert feasibility.roc_auc_score(y, p) > 0.80


def test_build_feasibility_matrix_and_quintile_calibration():
    X, names = feasibility.build_feasibility_matrix(
        aadt=np.array([100.0, np.nan, 5000.0, 20.0, 200.0]),
        trains=np.array([5.0, 10.0, np.nan, 0.0, 2.0]),
        alt_miles=np.array([0.2, np.inf, 0.4, 0.1, 0.8]),
        alt_is_gs=np.array([True, False, False, False, True]),
        main_tracks=np.array([1.0, np.nan, 2.0, 1.0, 3.0]),
        traffic_lanes=np.array([2.0, 2.0, 4.0, np.nan, 2.0]),
        highway_paved=["No", "Yes", "Yes", "No", None],
        highway_near=["No", "Yes", "Yes", "No", None],
        wd_codes=["Crossbucks", "Flashing lights", "All other Gates", "Stop signs", "Unknown"],
        dev_types=["Open Space", "Residential", "Commercial", "Industrial", None],
    )
    assert X.shape == (5, len(names))
    assert np.all(np.isfinite(X))
    assert X[0, names.index("unpaved")] == 1.0
    assert X[0, names.index("alt_is_grade_sep")] == 1.0
    assert "aadt_missing" not in names

    y = np.array([0, 0, 0, 0, 0, 0, 0, 1, 1, 1])
    p = np.linspace(0.01, 0.50, 10)
    qs = feasibility.quintile_calibration(y, p)
    assert len(qs) == 5
    assert sum(q["n"] for q in qs) == 10
    assert sum(q["closed_actual"] for q in qs) == 3
    assert qs[-1]["obs_rate_pct"] > qs[0]["obs_rate_pct"]
    assert all(q["pred_4yr_pct"] < q["pred_7yr_pct"] for q in qs)


def test_pareto_filtering_and_feasibility_weighted_mip():
    from railmetry import allocator
    # Crossing 0: high risk (0.8), hard to close (p=0.02); Crossing 1: medium risk (0.4), easy to close (p=0.20)
    lat = np.array([41.000, 42.000])
    lon = np.array([-87.000, -87.000])
    gs_lat = np.array([41.001, 42.001])
    gs_lon = np.array([-87.000, -87.000])
    alt_mi, alt_idx, alt_is_gs = allocator.find_nearest_alternate(lat, lon, gs_lat, gs_lon)
    lam = np.array([0.8, 0.4])
    opts, pairs = allocator.build_options(
        lam, ["Crossbucks", "Crossbucks"], ["No", "No"], np.array([200.0, 200.0]),
        alt_mi, alt_idx, alt_is_grade_sep=alt_is_gs,
    )
    # Budget $100K buys 1 closure: unconstrained picks crossing 0 (0.8 > 0.4)
    ch_u, _, _ = allocator.solve_mckp_mip(opts, 100.0, pairs)
    assert ch_u == {0: "closure"}
    # Feasibility-weighted (p=[0.02, 0.20]): 0.4*0.20=0.08 > 0.8*0.02=0.016 -> switches to crossing 1!
    p = np.array([0.02, 0.20])
    opts_w = [(i, c, cost, ben * float(p[i])) if c == "closure" else (i, c, cost, ben) for i, c, cost, ben in opts]
    ch_w, _, _ = allocator.solve_mckp_mip(opts_w, 100.0, pairs)
    assert ch_w == {1: "closure"}


def test_recalibrate_probabilities_and_two_stage_options():
    p_raw = np.array([0.01, 0.03, 0.05, 0.12, 0.25])
    p_cal = feasibility.recalibrate_probabilities(p_raw, target_mean=0.02)
    assert float(np.mean(p_cal)) == pytest.approx(0.02, abs=1e-4)
    # Order-preserving (monotone logit shift)
    assert np.all(np.diff(p_cal) > 0)

    # Two-stage attempt_closure: generates blended option for each engineering fallback
    opts_full = [
        (0, "fls", 337.0, 5.0),
        (0, "gates_passive", 574.0, 7.8),
        (0, "closure", 100.0, 10.0),
    ]
    p_close = np.array([0.10])
    opts_2s, fb_map = feasibility.build_two_stage_options(opts_full, p_close, attempt_cost_k=20.0)
    assert fb_map[(0, "attempt:fls")] == ("fls", pytest.approx(0.10))
    assert fb_map[(0, "attempt:gates_passive")] == ("gates_passive", pytest.approx(0.10))
    att_fls = [o for o in opts_2s if o[1] == "attempt:fls"][0]
    assert att_fls[2] == pytest.approx(20.0 + 0.10 * 100.0 + 0.90 * 337.0)
    assert att_fls[3] == pytest.approx(0.10 * 10.0 + 0.90 * 5.0)
    assert att_fls[2] < 337.0 and att_fls[3] > 5.0

    # Verify no-orphan pairs apply to attempt:* options in both MIP and greedy
    opts_pair = [
        (0, "attempt:fls", 100.0, 10.0),
        (1, "attempt:gates_passive", 100.0, 9.0),
    ]
    ch_m, _, _ = allocator.solve_mckp_mip(opts_pair, 250.0, [(0, 1)])
    ch_g, _, _ = allocator.solve_mckp_greedy(opts_pair, 250.0, [(0, 1)])
    assert sum(1 for c in ch_m.values() if c.startswith("attempt:")) == 1
    assert sum(1 for c in ch_g.values() if c.startswith("attempt:")) == 1
