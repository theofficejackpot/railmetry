"""Leak-free crossing closure-feasibility model and safety-vs.-feasibility Pareto frontier.

Fits an L2-regularized logistic regression predicting real-world crossing closure probability
from strictly point-in-time structural features (2014-12-31 open public at-grade crossings ->
actually closed by 2021-12-31), validates out-of-sample on 2021-12-31 -> 2025-12-31 actual
closures, and sweeps closure-feasibility constraints + feasibility-weighted objectives inside
the exact diverted-traffic HiGHS MIP allocator ($100M lifecycle budget).
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import numpy as np
import psycopg
from scipy.optimize import minimize

from railmetry import allocator
from railmetry.sources.base import NotReady

log = logging.getLogger("railmetry")

FEATURE_LABELS: dict[str, str] = {
    "log_aadt": "log(1 + AADT) [higher traffic]",
    "log_trains": "log(1 + trains/day)",
    "log_alt_dist": "log(1 + miles to nearest alternate)",
    "alt_is_grade_sep": "Nearest alternate is overpass/underpass",
    "log_tracks": "log(1 + main tracks)",
    "traffic_lanes": "Highway traffic lanes",
    "unpaved": "Unpaved road surface",
    "hwy_near_no": "No nearby highway intersection",
    "wd_passive": "Passive warning (vs. gated)",
    "wd_fls": "Flashing lights only (vs. gated)",
    "dev_open_space": "Land use: Open Space (vs. Residential)",
    "dev_industrial": "Land use: Industrial (vs. Residential)",
    "dev_commercial": "Land use: Commercial (vs. Residential)",
    "dev_institutional": "Land use: Institutional (vs. Residential)",
}


def roc_auc_score(y_true: np.ndarray, y_score: np.ndarray) -> float:
    """Exact rank-based ROC AUC (Mann-Whitney U), tie-aware, zero external ML dependencies."""
    y = np.asarray(y_true, dtype=int)
    s = np.asarray(y_score, dtype=float)
    pos = int(np.sum(y == 1))
    neg = int(np.sum(y == 0))
    if pos == 0 or neg == 0:
        return 0.5
    order = np.argsort(s, kind="mergesort")
    s_sorted = s[order]
    y_sorted = y[order]
    # Average ranks for ties (1-indexed)
    n = len(s_sorted)
    ranks = np.empty(n, dtype=float)
    i = 0
    while i < n:
        j = i + 1
        while j < n and s_sorted[j] == s_sorted[i]:
            j += 1
        avg_rank = 0.5 * (i + 1 + j)
        ranks[i:j] = avg_rank
        i = j
    rank_sum_pos = float(np.sum(ranks[y_sorted == 1]))
    return float((rank_sum_pos - pos * (pos + 1) / 2.0) / (pos * neg))


@dataclass(frozen=True)
class LogisticModel:
    feature_names: tuple[str, ...]
    mean: np.ndarray
    scale: np.ndarray
    intercept: float
    coef_std: np.ndarray        # coefficients on standardized features
    coef_raw: np.ndarray        # coefficients on original feature scale

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        Xs = (X - self.mean) / self.scale
        z = np.clip(self.intercept + Xs @ self.coef_std, -30.0, 30.0)
        return 1.0 / (1.0 + np.exp(-z))


def fit_logistic_l2(
    X: np.ndarray,
    y: np.ndarray,
    feature_names: tuple[str, ...],
    *,
    l2: float = 1e-2,
) -> LogisticModel:
    """Fit L2-regularized binary logistic regression via L-BFGS-B (intercept unpenalized)."""
    n, p = X.shape
    mean = np.mean(X, axis=0)
    scale = np.std(X, axis=0)
    scale = np.where(scale < 1e-8, 1.0, scale)
    Xs = (X - mean) / scale
    y_f = np.asarray(y, dtype=float)

    def _loss_and_grad(w: np.ndarray) -> tuple[float, np.ndarray]:
        b = w[0]
        beta = w[1:]
        z = np.clip(b + Xs @ beta, -30.0, 30.0)
        # Numerically stable log(1 + exp(z)) - y*z
        loss = float(np.mean(np.logaddexp(0.0, z) - y_f * z)) + 0.5 * l2 * float(np.dot(beta, beta)) / n
        prob = 1.0 / (1.0 + np.exp(-z))
        diff = (prob - y_f) / n
        grad = np.empty_like(w)
        grad[0] = float(np.sum(diff))
        grad[1:] = Xs.T @ diff + (l2 / n) * beta
        return loss, grad

    p0 = float(np.clip(np.mean(y_f), 1e-4, 1.0 - 1e-4))
    w0 = np.zeros(p + 1, dtype=float)
    w0[0] = float(np.log(p0 / (1.0 - p0)))
    res = minimize(_loss_and_grad, w0, jac=True, method="L-BFGS-B", options={"ftol": 1e-12, "maxiter": 500})
    if not res.success:
        raise RuntimeError(f"Logistic regression failed to converge: {res.message}")

    b_hat = float(res.x[0])
    coef_std = res.x[1:].astype(float)
    coef_raw = coef_std / scale
    return LogisticModel(
        feature_names=feature_names,
        mean=mean,
        scale=scale,
        intercept=b_hat,
        coef_std=coef_std,
        coef_raw=coef_raw,
    )


def build_feasibility_matrix(
    aadt: np.ndarray,
    trains: np.ndarray,
    alt_miles: np.ndarray,
    alt_is_gs: np.ndarray,
    main_tracks: np.ndarray,
    traffic_lanes: np.ndarray,
    highway_paved: list[str | None],
    highway_near: list[str | None],
    wd_codes: list[str],
    dev_types: list[str | None],
) -> tuple[np.ndarray, tuple[str, ...]]:
    """Build strictly structural feature matrix for crossing closure-likelihood modeling.

    Note: omits `aadt_missing` because <50 training rows lack AADT (complete separation).
    """
    n = len(aadt)
    med_aadt = float(np.nanmedian(aadt)) if np.any(~np.isnan(aadt)) else 0.0
    log_aadt = np.log1p(np.maximum(np.nan_to_num(aadt, nan=med_aadt), 0.0))
    log_trains = np.log1p(np.maximum(np.nan_to_num(trains, nan=0.0), 0.0))
    log_alt_dist = np.log1p(np.clip(np.nan_to_num(alt_miles, nan=10.0, posinf=10.0), 0.0, 10.0))
    gs_flag = np.asarray(alt_is_gs, dtype=float)
    log_tracks = np.log1p(np.maximum(np.nan_to_num(main_tracks, nan=1.0), 0.0))
    lanes = np.clip(np.nan_to_num(traffic_lanes, nan=2.0), 0.0, 12.0)
    unpaved = np.array([1.0 if (p == "No") else 0.0 for p in highway_paved], dtype=float)
    hwy_no = np.array([1.0 if (h == "No") else 0.0 for h in highway_near], dtype=float)
    wd_pass = np.array([1.0 if (w in allocator.PASSIVE_WD) else 0.0 for w in wd_codes], dtype=float)
    wd_fls = np.array([1.0 if (w in allocator.FLS_WD) else 0.0 for w in wd_codes], dtype=float)
    dev_open = np.array([1.0 if (d == "Open Space") else 0.0 for d in dev_types], dtype=float)
    dev_ind = np.array([1.0 if (d == "Industrial") else 0.0 for d in dev_types], dtype=float)
    dev_com = np.array([1.0 if (d == "Commercial") else 0.0 for d in dev_types], dtype=float)
    dev_inst = np.array([1.0 if (d == "Institutional") else 0.0 for d in dev_types], dtype=float)

    names = (
        "log_aadt", "log_trains", "log_alt_dist", "alt_is_grade_sep",
        "log_tracks", "traffic_lanes", "unpaved", "hwy_near_no",
        "wd_passive", "wd_fls", "dev_open_space", "dev_industrial", "dev_commercial", "dev_institutional",
    )
    X = np.column_stack([
        log_aadt, log_trains, log_alt_dist, gs_flag,
        log_tracks, lanes, unpaved, hwy_no,
        wd_pass, wd_fls, dev_open, dev_ind, dev_com, dev_inst,
    ])
    assert X.shape == (n, len(names))
    return X, names


def quintile_calibration(y_true: np.ndarray, p_pred: np.ndarray) -> list[dict]:
    """Compute observed closure rate and lift across predicted feasibility quintiles (1=hardest, 5=easiest)."""
    y = np.asarray(y_true, dtype=float)
    p = np.asarray(p_pred, dtype=float)
    base_rate = float(np.mean(y)) if len(y) else 0.0
    order = np.argsort(p, kind="mergesort")
    splits = np.array_split(order, 5)
    out = []
    for q_idx, idxs in enumerate(splits, start=1):
        obs_r = float(np.mean(y[idxs]))
        pred_7 = float(np.mean(p[idxs]))
        pred_4 = float(np.mean(1.0 - np.power(np.clip(1.0 - p[idxs], 1e-9, 1.0), 4.0 / 7.0)))
        out.append({
            "quintile": q_idx,
            "label": ("Q1 (hardest)", "Q2", "Q3", "Q4", "Q5 (easiest)")[q_idx - 1],
            "n": int(len(idxs)),
            "closed_actual": int(np.sum(y[idxs])),
            "obs_rate_pct": round(100.0 * obs_r, 2),
            "pred_7yr_pct": round(100.0 * pred_7, 2),
            "pred_4yr_pct": round(100.0 * pred_4, 2),
            "lift_vs_avg": round(obs_r / max(base_rate, 1e-9), 2),
        })
    return out


_END_OPEN_CTE = """
timeline AS (
    SELECT
        seq, FALSE AS is_current, crossing_id, revision_date, reason_code,
        CASE
            WHEN crossing_closed = 'Yes' OR reason_code = '16' THEN FALSE
            WHEN crossing_closed = 'No'  OR reason_code = '19' THEN TRUE
            ELSE NULL
        END AS eff_open
    FROM clean.fra_crossing_history
    WHERE revision_date <= %s::date OR revision_date IS NULL
    UNION ALL
    SELECT
        0::bigint AS seq, TRUE AS is_current, crossing_id, revision_date, reason_code,
        CASE
            WHEN crossing_closed = 'Yes' OR reason_code = '16' THEN FALSE
            WHEN crossing_closed = 'No'  OR reason_code = '19' THEN TRUE
            ELSE NULL
        END AS eff_open
    FROM clean.fra_crossing_inventory
    WHERE revision_date <= %s::date OR revision_date IS NULL
),
end_open AS (
    SELECT DISTINCT ON (crossing_id) crossing_id, eff_open AS is_open
    FROM timeline
    WHERE eff_open IS NOT NULL
    ORDER BY crossing_id, (revision_date IS NULL) ASC, revision_date DESC NULLS LAST,
             is_current DESC, (reason_code IN ('15','14','16','19','23')) DESC NULLS LAST, seq DESC
)
"""


def _load_snapshot_for_feasibility(conn: psycopg.Connection, as_of: str, end_date: str) -> dict:
    """Load open public at-grade crossings at `as_of` plus exact closure outcome as of `end_date`."""
    rows = conn.execute(
        f"""
        WITH {_END_OPEN_CTE}
        SELECT
            a.crossing_id, a.latitude, a.longitude,
            a.aadt, a.trains_per_day, a.main_tracks, a.traffic_lanes,
            a.highway_paved, a.highway_near, a.wd_code, a.development_type,
            (COALESCE(b.is_open, TRUE) = FALSE) AS closed_later
        FROM mart.crossing_snapshots a
        LEFT JOIN end_open b USING (crossing_id)
        WHERE a.as_of_date = %s::date
          AND a.is_open AND a.crossing_type = 'Public' AND a.crossing_position = 'At Grade'
          AND a.latitude IS NOT NULL AND a.longitude IS NOT NULL
        ORDER BY a.crossing_id
        """,
        (end_date, end_date, as_of),
    ).fetchall()
    if not rows:
        raise NotReady(f"missing crossing snapshot for as_of={as_of}")

    gs_lat, gs_lon = allocator._load_grade_separated(conn, as_of)
    lat = np.array([float(r[1]) for r in rows])
    lon = np.array([float(r[2]) for r in rows])
    alt_mi, alt_idx, alt_is_gs = allocator.find_nearest_alternate(lat, lon, gs_lat, gs_lon)
    aadt = np.array([np.nan if r[3] is None else float(r[3]) for r in rows])
    trains = np.array([np.nan if r[4] is None else float(r[4]) for r in rows])
    tracks = np.array([np.nan if r[5] is None else float(r[5]) for r in rows])
    lanes = np.array([np.nan if r[6] is None else float(r[6]) for r in rows])
    paved = [r[7] for r in rows]
    near = [r[8] for r in rows]
    wds = [r[9] or "Unknown" for r in rows]
    devs = [r[10] for r in rows]
    closed = np.array([1 if r[11] else 0 for r in rows], dtype=int)

    X, names = build_feasibility_matrix(
        aadt, trains, alt_mi, alt_is_gs, tracks, lanes, paved, near, wds, devs,
    )
    return {
        "crossing_ids": [r[0] for r in rows],
        "lat": lat, "lon": lon, "alt_mi": alt_mi, "alt_idx": alt_idx, "alt_is_gs": alt_is_gs,
        "aadt": aadt, "trains": trains, "wd_codes": wds, "hwy_near": near,
        "X": X, "feature_names": names, "closed": closed,
    }


def _public_vs_private_closure_rates(conn: psycopg.Connection) -> list[dict]:
    """Summary of public vs. private real-world at-grade closure rates across exact 2015-2021 and 2022-2025 windows."""
    out = []
    for label, start_d, end_d in (("2015-2021 (7 yr)", "2014-12-31", "2021-12-31"),
                                  ("2022-2025 (4 yr)", "2021-12-31", "2025-12-31")):
        rows = conn.execute(
            f"""
            WITH {_END_OPEN_CTE}
            SELECT
                a.crossing_type,
                count(*)::int AS open_n,
                count(*) FILTER (WHERE COALESCE(b.is_open, TRUE) = FALSE)::int AS closed_n
            FROM mart.crossing_snapshots a
            LEFT JOIN end_open b USING (crossing_id)
            WHERE a.as_of_date = %s::date
              AND a.is_open AND a.crossing_position = 'At Grade'
              AND a.latitude IS NOT NULL AND a.longitude IS NOT NULL
              AND a.crossing_type IN ('Public', 'Private')
            GROUP BY 1 ORDER BY 1 DESC
            """,
            (end_d, end_d, start_d),
        ).fetchall()
        for ctype, open_n, closed_n in rows:
            out.append({
                "window": label,
                "crossing_type": ctype,
                "open_n": int(open_n),
                "closed_n": int(closed_n),
                "close_rate_pct": round(100.0 * closed_n / max(open_n, 1), 2),
            })
    return out


def run_closure_feasibility(
    conn: psycopg.Connection,
    *,
    budget_m: int = 100,
    seed: int = 42,
) -> dict:
    """Fit leak-free closure-likelihood model (2014->2021), validate out-of-sample (2021->2025),
    and evaluate the feasibility-weighted MIP & safety-vs.-feasibility Pareto trade-off curve
    on actual 2022-2025 collisions (net of diverted traffic).

    Persists aggregate summary into mart.model_run (variant='closure_feasibility_v1').
    """
    # 1. Fit strictly leak-free closure-likelihood model on 2014-12-31 -> closed by 2021-12-31;
    #    validate on exact 2021-12-31 -> closed by 2025-12-31 (matching the 4-yr collision backtest).
    tr = _load_snapshot_for_feasibility(conn, "2014-12-31", "2021-12-31")
    te = _load_snapshot_for_feasibility(conn, "2021-12-31", "2025-12-31")
    model = fit_logistic_l2(tr["X"], tr["closed"], tr["feature_names"])

    p_tr = model.predict_proba(tr["X"])
    p_te = model.predict_proba(te["X"])
    auc_tr = roc_auc_score(tr["closed"], p_tr)
    auc_te_all = roc_auc_score(te["closed"], p_te)

    # 2. Load Stage 4 crossing risk scores on the EXACT 2021-12-31 population to align with allocator
    run_row = conn.execute(
        "SELECT run_id, data_as_of, metrics FROM mart.model_run "
        "WHERE model_family = 'crossing_risk' AND variant = 'stage4_asof_structural' "
        "ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    if not run_row:
        raise NotReady("stage4_asof_structural run not found in mart.model_run")
    src_run_id, data_as_of, src_metrics = run_row
    theta = float(src_metrics["nb_theta"])
    beta_aadt = float(src_metrics.get("beta_aadt", allocator.DEFAULT_BETA_AADT))

    sc_rows = conn.execute(
        """
        SELECT crossing_id, y_train, y_test, pred_nb
        FROM mart.crossing_model_scores
        WHERE run_id = %s
        ORDER BY crossing_id
        """,
        (src_run_id,),
    ).fetchall()
    sc_map = {r[0]: (float(r[1]), float(r[2]), float(r[3])) for r in sc_rows}
    if len(sc_map) != len(te["crossing_ids"]):
        raise NotReady(f"crossing_model_scores ({len(sc_map)}) does not match 2021-12-31 snapshot ({len(te['crossing_ids'])})")

    n = len(te["crossing_ids"])
    y_train = np.array([sc_map[cid][0] for cid in te["crossing_ids"]], dtype=float)
    y_test = np.array([sc_map[cid][1] for cid in te["crossing_ids"]], dtype=float)
    pred_nb = np.array([sc_map[cid][2] for cid in te["crossing_ids"]], dtype=float)
    lam_eb = allocator.empirical_bayes_rate(pred_nb, y_train, theta=theta, train_years=7)

    # 3. Build diverted-traffic allocator options + baseline hazard-ranked device upgrades
    spill_map = allocator.closure_spillover_map(te["aadt"], te["alt_idx"], te["alt_is_gs"], beta_aadt=beta_aadt)
    opts_full, pairs_full = allocator.build_options(
        lam_eb, te["wd_codes"], te["hwy_near"], te["aadt"], te["alt_mi"], te["alt_idx"],
        alt_is_grade_sep=te["alt_is_gs"], beta_aadt=beta_aadt, allow_closure=True,
    )
    opts_noc, _ = allocator.build_options(
        lam_eb, te["wd_codes"], te["hwy_near"], te["aadt"], te["alt_mi"], te["alt_idx"],
        alt_is_grade_sep=te["alt_is_gs"], beta_aadt=beta_aadt, allow_closure=False,
    )

    elig_idxs = np.array(sorted({i for i, c, _, _ in opts_full if c == "closure"}), dtype=int)
    auc_te_elig = roc_auc_score(te["closed"][elig_idxs], p_te[elig_idxs])
    quintiles_all = quintile_calibration(te["closed"], p_te)
    quintiles_elig = quintile_calibration(te["closed"][elig_idxs], p_te[elig_idxs])

    # Feasibility percentiles within the closure-eligible pool (0 = hardest, 100 = easiest)
    p_elig = p_te[elig_idxs]
    mean_p_elig = float(np.mean(p_elig))
    elig_pct_rank = np.zeros(n, dtype=float)
    order_e = np.argsort(p_elig, kind="mergesort")
    ranks_e = np.empty(len(elig_idxs), dtype=float)
    ranks_e[order_e] = 100.0 * (np.arange(len(elig_idxs)) + 0.5) / len(elig_idxs)
    elig_pct_rank[elig_idxs] = ranks_e

    point_cmfs = {code: t.cmf for code, t in allocator.TREATMENTS.items()}
    bk = float(budget_m) * 1000.0
    sec130_score = allocator.usdot_style_hazard_score(te["trains"], te["aadt"], te["wd_codes"], y_train)
    haz_ch, _, haz_pv = allocator.solve_rank_gates_baseline(sec130_score, opts_full, bk)
    bt_haz = allocator.eval_portfolio(haz_ch, y_test, point_cmfs, 1.0)
    v_haz = allocator.portfolio_crossing_vector(n, haz_ch, y_test, point_cmfs)

    # Helper to solve, score on 2022-2025 actuals, and compute bootstrap CI + real-world closure rate
    def _eval_scenario(
        code_name: str,
        label: str,
        kind: str,
        opts_in: list[tuple[int, str, float, float]],
        pairs_in: list[tuple[int, int]],
        min_pct_display: float | None,
    ) -> dict:
        ch, cost, mip_obj = allocator.solve_mckp_mip(opts_in, bk, pairs_in)
        gr_ch, gr_cost, gr_ben = allocator.solve_mckp_greedy(opts_in, bk, pairs_in)
        if gr_ben > mip_obj:
            ch, cost = gr_ch, gr_cost

        # Always report TRUE unweighted net modeled PV & TRUE 2022-2025 realized net collisions prevented
        pvf = allocator.pv_factor()
        pv_net = allocator.eval_portfolio(ch, lam_eb, point_cmfs, pvf, spill_map)
        bt_net = allocator.eval_portfolio(ch, y_test, point_cmfs, 1.0, spill_map)
        bt_gross = allocator.eval_portfolio(ch, y_test, point_cmfs, 1.0, spill_map=None)

        # Expected realized 2022-2025 collisions prevented if each closure succeeds with 4-yr P(close)
        bt_feas_expected = 0.0
        for i, c in ch.items():
            if c == "closure":
                alt_j, sf = spill_map.get(i, (-1, 0.0))
                net_i = y_test[i] - (0.0 if alt_j < 0 else y_test[alt_j] * sf)
                p_4yr = 1.0 - (max(1.0 - float(p_te[i]), 1e-9)) ** (4.0 / 7.0)
                bt_feas_expected += p_4yr * net_i
            else:
                bt_feas_expected += y_test[i] * (1.0 - point_cmfs[c])

        cl_idxs = [i for i, c in ch.items() if c == "closure"]
        n_cl = len(cl_idxs)
        v_m = allocator.portfolio_crossing_vector(n, ch, y_test, point_cmfs, spill_map)
        diff = v_m - v_haz
        if n_cl == 0 or code_name == "min_pct_0":
            b_seed = seed + 1000 + int(budget_m)
        else:
            import zlib
            b_seed = seed + 4000 + (zlib.crc32(code_name.encode("utf-8")) % 100000)
        b_rng = np.random.default_rng(b_seed)
        boots = np.array([float(np.dot(b_rng.multinomial(n, np.full(n, 1.0 / n)), diff)) for _ in range(500)])
        mean_p = float(np.mean(p_te[cl_idxs])) if n_cl else 0.0
        mean_pct = float(np.mean(elig_pct_rank[cl_idxs])) if n_cl else 100.0
        real_closed = int(np.sum(te["closed"][cl_idxs])) if n_cl else 0
        real_rate = 100.0 * real_closed / max(n_cl, 1) if n_cl else 0.0
        elig_base_rate = 100.0 * float(np.mean(te["closed"][elig_idxs]))

        return {
            "code": code_name,
            "label": label,
            "kind": kind,
            "min_feas_pct": min_pct_display,
            "crossings": len(ch),
            "closures": n_cl,
            "spend_m": round(cost / 1000.0, 2),
            "pv_net": round(pv_net, 1),
            "bt_gross": round(bt_gross, 1),
            "bt_net": round(bt_net, 1),
            "bt_feas_expected": round(bt_feas_expected, 1),
            "gain_vs_haz_pct": round(100.0 * (bt_net / max(bt_haz, 1e-9) - 1.0), 1),
            "boot_lo": round(float(np.percentile(boots, 2.5)), 1),
            "boot_hi": round(float(np.percentile(boots, 97.5)), 1),
            "mean_pred_7yr_close_pct": round(100.0 * mean_p, 2),
            "mean_feas_percentile": round(mean_pct, 1),
            "real_2022_2025_closed": real_closed,
            "real_2022_2025_close_rate_pct": round(real_rate, 2),
            "real_close_lift_vs_elig": round(real_rate / max(elig_base_rate, 1e-6), 2) if n_cl else 0.0,
        }

    # 4. Pareto trade-off curve sweeping minimum closure-feasibility cutoff (from easiest-only to unconstrained)
    pareto_curve: list[dict] = []
    pareto_curve.append(_eval_scenario("no_closures", "Engineering upgrades only (no closures)", "threshold", opts_noc, [], 100.0))

    for min_pct, lbl in (
        (90.0, "Easiest 10% of closure candidates only"),
        (75.0, "Easiest 25% of closure candidates"),
        (50.0, "Above-median feasibility (easiest 50%)"),
        (25.0, "Top 75% feasibility (drop hardest 25%)"),
        (0.0,  "Unconstrained closures (all eligible)"),
    ):
        allowed = {int(i) for i in elig_idxs if elig_pct_rank[i] >= min_pct}
        opts_t = [o for o in opts_full if o[1] != "closure" or o[0] in allowed]
        pairs_t = [(a, b) for a, b in pairs_full if a in allowed and b in allowed]
        pareto_curve.append(_eval_scenario(f"min_pct_{int(min_pct)}", lbl, "threshold", opts_t, pairs_t, min_pct))

    # 5. Feasibility-weighted MIP objectives:
    #    (a) Relative feasibility-weighted: multiply closure benefit by (p_i / mean_p_elig) -> favors
    #        both high-value AND achievable closures at neutral overall closure propensity.
    #    (b) Literal expected-value weighted: multiply closure benefit by raw 7-yr P(closure) ->
    #        reflects unincentivized probability that a closure negotiation succeeds.
    opts_rel = [
        (i, c, cost, ben * (float(p_te[i]) / max(mean_p_elig, 1e-6))) if c == "closure" else (i, c, cost, ben)
        for i, c, cost, ben in opts_full
    ]
    opts_raw = [
        (i, c, cost, ben * float(p_te[i])) if c == "closure" else (i, c, cost, ben)
        for i, c, cost, ben in opts_full
    ]
    weighted_models = [
        _eval_scenario(
            "feas_weighted_rel",
            "Feasibility-weighted MIP (benefit x relative P(close))",
            "weighted", opts_rel, pairs_full, None,
        ),
        _eval_scenario(
            "feas_weighted_raw",
            "Expected-value MIP (benefit x raw 7-yr P(close))",
            "weighted", opts_raw, pairs_full, None,
        ),
    ]

    # 6. Feature odds ratios (sorted by absolute standardized effect size)
    odds_ratios = []
    for idx, fname in enumerate(model.feature_names):
        odds_ratios.append({
            "feature": fname,
            "label": FEATURE_LABELS.get(fname, fname),
            "coef_raw": round(float(model.coef_raw[idx]), 4),
            "odds_ratio": round(float(np.exp(model.coef_raw[idx])), 3),
            "std_effect": round(float(model.coef_std[idx]), 3),
        })
    odds_ratios.sort(key=lambda r: -abs(r["std_effect"]))

    uncon = pareto_curve[-1]
    easy25 = next(r for r in pareto_curve if r["code"] == "min_pct_75")
    med50 = next(r for r in pareto_curve if r["code"] == "min_pct_50")
    noc = pareto_curve[0]
    w_rel = weighted_models[0]

    payload = {
        "source_crossing_run_id": int(src_run_id),
        "data_as_of": str(data_as_of),
        "budget_m": budget_m,
        "train_window": "2015-2021 (2014-12-31 open public at-grade)",
        "test_window": "2022-2025 (2021-12-31 open public at-grade)",
        "n_train": int(len(tr["closed"])),
        "closed_train": int(np.sum(tr["closed"])),
        "train_close_rate_pct": round(100.0 * float(np.mean(tr["closed"])), 2),
        "n_test": int(n),
        "closed_test": int(np.sum(te["closed"])),
        "test_close_rate_pct": round(100.0 * float(np.mean(te["closed"])), 2),
        "n_closure_eligible": int(len(elig_idxs)),
        "elig_test_closed": int(np.sum(te["closed"][elig_idxs])),
        "elig_test_close_rate_pct": round(100.0 * float(np.mean(te["closed"][elig_idxs])), 2),
        "auc_train": round(auc_tr, 4),
        "auc_test_all": round(auc_te_all, 4),
        "auc_test_eligible": round(auc_te_elig, 4),
        "public_vs_private": _public_vs_private_closure_rates(conn),
        "odds_ratios": odds_ratios,
        "quintiles_all": quintiles_all,
        "quintiles_eligible": quintiles_elig,
        "bt_haz_baseline": round(bt_haz, 1),
        "pareto_curve": pareto_curve,
        "weighted_models": weighted_models,
        "policy_gap": {
            "unconstrained_bt_net": uncon["bt_net"],
            "feas_weighted_bt_net": w_rel["bt_net"],
            "above_median_bt_net": med50["bt_net"],
            "easiest_25pct_bt_net": easy25["bt_net"],
            "no_closures_bt_net": noc["bt_net"],
            "gap_uncon_vs_feas_weighted": round(uncon["bt_net"] - w_rel["bt_net"], 1),
            "gap_uncon_vs_easiest25": round(uncon["bt_net"] - easy25["bt_net"], 1),
            "gap_uncon_vs_above_median": round(uncon["bt_net"] - med50["bt_net"], 1),
            "share_captured_by_feas_weighted_pct": round(
                100.0 * (w_rel["bt_net"] - noc["bt_net"]) / max(uncon["bt_net"] - noc["bt_net"], 1e-6), 1
            ),
            "share_captured_by_above_median_pct": round(
                100.0 * (med50["bt_net"] - noc["bt_net"]) / max(uncon["bt_net"] - noc["bt_net"], 1e-6), 1
            ),
            "share_captured_by_easiest25_pct": round(
                100.0 * (easy25["bt_net"] - noc["bt_net"]) / max(uncon["bt_net"] - noc["bt_net"], 1e-6), 1
            ),
        },
    }

    params = {
        "source_crossing_run_id": int(src_run_id),
        "budget_m": budget_m,
        "model": "L2-regularized logistic regression (scipy L-BFGS-B)",
        "features": list(model.feature_names),
        "diverted_traffic_beta_aadt": round(beta_aadt, 4),
    }

    conn.commit()
    with conn.transaction():
        conn.execute("DELETE FROM mart.model_run WHERE model_family = 'crossing_allocator' AND variant = 'closure_feasibility_v1'")
        rid = conn.execute(
            """
            INSERT INTO mart.model_run
              (model_family, variant, data_as_of, train_start, train_end, test_start, test_end, params, metrics)
            VALUES ('crossing_allocator', 'closure_feasibility_v1', %s::date, 2015, 2021, 2022, 2025, %s::jsonb, %s::jsonb)
            RETURNING run_id
            """,
            (data_as_of, json.dumps(params), json.dumps(payload)),
        ).fetchone()[0]
    payload["run_id"] = int(rid)
    return payload
