"""Leak-free historical closure-propensity model, two-stage closure-attempt MIP,
safety-vs.-propensity Pareto frontier, and USDOT dollar valuation of the incentive gap.

Fits an L2-regularized logistic regression predicting historical crossing closure propensity
from strictly point-in-time structural features (2014-12-31 open public at-grade crossings ->
actually closed by 2021-12-31), validates out-of-sample on exact 2021-12-31 -> 2025-12-31
closures, evaluates a realistic two-stage closure-attempt decision (attempt closure; if
negotiations fail, fall back to the crossing's best engineering device upgrade), and converts
the safety gap between propensity-weighted and unconstrained closures into USDOT societal crash
costs using empirical FRA Form 57 fatality and injury rates.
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

# USDOT Departmental Guidance on Valuation of a Statistical Life (2024 USD: $13.7M).
# Conservative non-fatal injury floor: 0.015 * VSL (~$205.5K, between USDOT MAIS-1 and MAIS-2).
USDOT_VSL_2024_M = 13.7
USDOT_INJURY_CONSERVATIVE_M = 0.015 * USDOT_VSL_2024_M
DEFAULT_ATTEMPT_COST_K = 20.0   # outreach / engineering study / negotiation attempt cost ($K)

FEATURE_SPEC: dict[str, tuple[str, str, float]] = {
    # feature -> (display label, human unit description, delta in raw feature units for interpretable OR)
    "wd_passive": ("Passive warning (vs. gated)", "vs. gated crossing", 1.0),
    "wd_fls": ("Flashing lights only (vs. gated)", "vs. gated crossing", 1.0),
    "log_alt_dist": ("Detour distance to nearest alternate", "per +1 mi detour (from 0.25 mi)", float(np.log1p(1.25) - np.log1p(0.25))),
    "log_tracks": ("Track count", "2 main tracks vs. 1 track", float(np.log1p(2.0) - np.log1p(1.0))),
    "log_trains": ("Train volume", "per +10 trains/day (from 5/day)", float(np.log1p(15.0) - np.log1p(5.0))),
    "log_aadt": ("Highway traffic (AADT)", "per 2x AADT", float(np.log(2.0))),
    "alt_is_grade_sep": ("Overpass/underpass alternate", "grade-separated vs. at-grade", 1.0),
    "unpaved": ("Unpaved road surface", "unpaved vs. paved", 1.0),
    "hwy_near_no": ("No nearby highway intersection", "no vs. yes", 1.0),
    "traffic_lanes": ("Highway traffic lanes", "per +1 lane", 1.0),
    "dev_industrial": ("Land use: Industrial", "vs. Residential", 1.0),
    "dev_commercial": ("Land use: Commercial", "vs. Residential", 1.0),
    "dev_open_space": ("Land use: Open Space", "vs. Residential", 1.0),
    "dev_institutional": ("Land use: Institutional", "vs. Residential", 1.0),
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
    WHERE (revision_date IS NOT NULL AND revision_date <= %s::date) OR COALESCE(is_sentinel_date, FALSE)
    UNION ALL
    SELECT
        9223372036854775807::bigint AS seq, TRUE AS is_current, crossing_id, revision_date, reason_code,
        CASE
            WHEN crossing_closed = 'Yes' OR reason_code = '16' THEN FALSE
            WHEN crossing_closed = 'No'  OR reason_code = '19' THEN TRUE
            ELSE NULL
        END AS eff_open
    FROM clean.fra_crossing_inventory
    WHERE (revision_date IS NOT NULL AND revision_date <= %s::date) OR COALESCE(is_sentinel_date, FALSE)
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
    if allocator.has_snapshot(conn, end_date):
        rows = conn.execute(
            """
            SELECT
                a.crossing_id, a.latitude, a.longitude,
                a.aadt, a.trains_per_day, a.main_tracks, a.traffic_lanes,
                a.highway_paved, a.highway_near, a.wd_code, a.development_type,
                (COALESCE(b.is_open, TRUE) = FALSE) AS closed_later,
                a.max_timetable_speed, a.state
            FROM mart.crossing_snapshots a
            LEFT JOIN mart.crossing_snapshots b
              ON b.crossing_id = a.crossing_id AND b.as_of_date = %s::date
            WHERE a.as_of_date = %s::date
              AND a.is_open AND a.crossing_type = 'Public' AND a.crossing_position = 'At Grade'
              AND a.latitude IS NOT NULL AND a.longitude IS NOT NULL
            ORDER BY a.crossing_id
            """,
            (end_date, as_of),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            WITH {_END_OPEN_CTE}
            SELECT
                a.crossing_id, a.latitude, a.longitude,
                a.aadt, a.trains_per_day, a.main_tracks, a.traffic_lanes,
                a.highway_paved, a.highway_near, a.wd_code, a.development_type,
                (COALESCE(b.is_open, TRUE) = FALSE) AS closed_later,
                a.max_timetable_speed, a.state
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

    gs_lat, gs_lon = allocator.load_grade_separated(conn, as_of)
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
    max_speed = np.array([np.nan if r[12] is None else float(r[12]) for r in rows])
    states = [r[13] or "UNKNOWN" for r in rows]

    X, names = build_feasibility_matrix(
        aadt, trains, alt_mi, alt_is_gs, tracks, lanes, paved, near, wds, devs,
    )
    return {
        "crossing_ids": [r[0] for r in rows],
        "state": states,
        "lat": lat, "lon": lon, "alt_mi": alt_mi, "alt_idx": alt_idx, "alt_is_gs": alt_is_gs,
        "aadt": aadt, "trains": trains, "max_speed": max_speed, "wd_codes": wds, "hwy_near": near,
        "X": X, "feature_names": names, "closed": closed,
    }


def recalibrate_probabilities(
    p: np.ndarray,
    target_mean: float,
    *,
    mask: np.ndarray | None = None,
) -> np.ndarray:
    """Shift log-odds intercept so mean predicted probability (optionally over `mask`) matches `target_mean`."""
    p_clip = np.clip(np.asarray(p, dtype=float), 1e-6, 1.0 - 1e-6)
    target = float(np.clip(target_mean, 1e-5, 1.0 - 1e-5))
    logits = np.log(p_clip / (1.0 - p_clip))
    sub = logits[mask] if mask is not None else logits
    lo, hi = -30.0, 30.0
    for _ in range(70):
        mid = 0.5 * (lo + hi)
        if float(np.mean(1.0 / (1.0 + np.exp(-np.clip(sub + mid, -30.0, 30.0))))) < target:
            lo = mid
        else:
            hi = mid
    shift = 0.5 * (lo + hi)
    return 1.0 / (1.0 + np.exp(-np.clip(logits + shift, -30.0, 30.0)))


def build_two_stage_options(
    opts_full: list[tuple[int, str, float, float]],
    p_close: np.ndarray,
    *,
    attempt_cost_k: float = DEFAULT_ATTEMPT_COST_K,
) -> tuple[list[tuple[int, str, float, float]], dict[tuple[int, str], tuple[str | None, float]]]:
    """Build MIP options where each closure-eligible crossing can choose a two-stage decision
    (`attempt:<fb_code>`) instead of a guaranteed closure:
      - Pay outreach/study cost `attempt_cost_k` to negotiate closure.
      - With probability p_i, closure succeeds (cost = closure cost, benefit = net closure benefit).
      - With probability (1 - p_i), negotiations fail and the agency falls back to device upgrade
        `fb_code` on the same crossing.

    Allows the MIP to pick the optimal fallback upgrade within each crossing's multiple-choice group.
    Returns (options_two_stage, fallback_map) keyed by (crossing_idx, option_code).
    """
    eng_by_i: dict[int, list[tuple[str, float, float]]] = {}
    close_by_i: dict[int, tuple[float, float]] = {}
    out: list[tuple[int, str, float, float]] = []

    for i, code, cost, ben in opts_full:
        if code == "closure":
            close_by_i[i] = (cost, ben)
        else:
            eng_by_i.setdefault(i, []).append((code, cost, ben))
            out.append((i, code, cost, ben))

    fallback_map: dict[tuple[int, str], tuple[str | None, float]] = {}
    for i, (c_cl, b_cl) in close_by_i.items():
        pi = float(np.clip(p_close[i], 0.0, 1.0))
        engs = eng_by_i.get(i) or [(None, 0.0, 0.0)]
        for fb_code, c_fb, b_fb in engs:
            opt_code = f"attempt:{fb_code or 'none'}"
            exp_cost = attempt_cost_k + pi * c_cl + (1.0 - pi) * c_fb
            exp_ben = pi * b_cl + (1.0 - pi) * b_fb
            if exp_ben > 0.0 and exp_cost > 0.0:
                out.append((i, opt_code, exp_cost, exp_ben))
                fallback_map[(i, opt_code)] = (fb_code, pi)

    return out, fallback_map


def _speed_band(speed: float) -> str:
    if np.isnan(speed):
        return "25-49 mph"
    if speed < 25.0:
        return "< 25 mph"
    if speed < 50.0:
        return "25-49 mph"
    return "50+ mph"


def _form57_crash_valuation(conn: psycopg.Connection, *, seed: int = 42, boot_b: int = 500) -> dict:
    """Compute empirical FRA Form 57 fatalities & injuries per public at-grade collision—both
    overall and by crossing Form 71 timetable speed band (fit strictly on 2015-2021)—with
    bootstrap 95% CIs on each speed band, converted to USDOT 2024 societal crash costs
    (VSL $13.7M + conservative injury floor $205.5K).
    """
    # Use pre-window 2014-12-31 snapshot for 2015-2021 incidents (avoiding survivorship bias from
    # crossings closed after fatal crashes during 2015-2021), falling back to 2021-12-31 if absent.
    pre_snap = "2014-12-31" if allocator.has_snapshot(conn, "2014-12-31") else "2021-12-31"
    rows = conn.execute(
        """
        SELECT
            CASE WHEN i.incident_date < DATE '2022-01-01' THEN '2015-2021' ELSE '2022-2025' END AS period,
            count(*)::int AS n_inc,
            sum(COALESCE(i.users_killed, 0))::int AS killed,
            sum(COALESCE(i.users_injured, 0))::int AS injured
        FROM clean.fra_crossing_incidents i
        JOIN mart.crossing_snapshots s
          ON s.crossing_id = i.crossing_id
         AND s.as_of_date = CASE WHEN i.incident_date < DATE '2022-01-01' THEN %s::date ELSE DATE '2021-12-31' END
         AND s.is_open AND s.crossing_type = 'Public' AND s.crossing_position = 'At Grade'
        WHERE i.incident_date >= DATE '2015-01-01' AND i.incident_date < DATE '2026-01-01'
        GROUP BY 1 ORDER BY 1
        """,
        (pre_snap,),
    ).fetchall()
    by_p = {}
    for p, n_inc, killed, injured in rows:
        mk = killed / max(n_inc, 1)
        mi = injured / max(n_inc, 1)
        vsl_only = mk * USDOT_VSL_2024_M
        with_inj = vsl_only + mi * USDOT_INJURY_CONSERVATIVE_M
        by_p[p] = {
            "n_incidents": int(n_inc),
            "killed": int(killed),
            "injured": int(injured),
            "mean_killed": round(mk, 4),
            "mean_injured": round(mi, 4),
            "cost_per_collision_vsl_only_m": round(vsl_only, 3),
            "cost_per_collision_m": round(with_inj, 3),
        }

    # Strictly pre-2022 (2015-2021) Form 71 timetable-speed-band incident costs with bootstrap CIs
    inc_rows = conn.execute(
        """
        SELECT
            CASE
                WHEN s.max_timetable_speed IS NULL THEN '25-49 mph'
                WHEN s.max_timetable_speed < 25 THEN '< 25 mph'
                WHEN s.max_timetable_speed < 50 THEN '25-49 mph'
                ELSE '50+ mph'
            END AS speed_band,
            COALESCE(i.users_killed, 0)::int AS killed,
            COALESCE(i.users_injured, 0)::int AS injured
        FROM clean.fra_crossing_incidents i
        JOIN mart.crossing_snapshots s
          ON s.crossing_id = i.crossing_id AND s.as_of_date = %s::date
         AND s.is_open AND s.crossing_type = 'Public' AND s.crossing_position = 'At Grade'
        WHERE i.incident_date >= DATE '2015-01-01' AND i.incident_date < DATE '2022-01-01'
        """,
        (pre_snap,),
    ).fetchall()
    band_k: dict[str, list[int]] = {"< 25 mph": [], "25-49 mph": [], "50+ mph": []}
    band_u: dict[str, list[int]] = {"< 25 mph": [], "25-49 mph": [], "50+ mph": []}
    for sb, k, u in inc_rows:
        band_k[sb].append(k)
        band_u[sb].append(u)

    rng = np.random.default_rng(seed + 777)
    by_speed: list[dict] = []
    band_boot_draws: dict[str, np.ndarray] = {}
    band_killed_draws: dict[str, np.ndarray] = {}
    for sb in ("< 25 mph", "25-49 mph", "50+ mph"):
        ka = np.array(band_k[sb], dtype=float)
        ua = np.array(band_u[sb], dtype=float)
        n_b = len(ka)
        costs = ka * USDOT_VSL_2024_M + ua * USDOT_INJURY_CONSERVATIVE_M
        pt = float(np.mean(costs)) if n_b else 0.0
        draws = np.empty(boot_b, dtype=float)
        k_draws = np.empty(boot_b, dtype=float)
        if n_b:
            idx_mat = rng.integers(0, n_b, size=(boot_b, n_b))
            draws = np.mean(costs[idx_mat], axis=1)
            k_draws = np.mean(ka[idx_mat], axis=1)
        else:
            draws.fill(0.0)
            k_draws.fill(0.0)
        band_boot_draws[sb] = draws
        band_killed_draws[sb] = k_draws
        by_speed.append({
            "speed_band": sb,
            "n_incidents": int(n_b),
            "mean_killed": round(float(np.mean(ka)) if n_b else 0.0, 4),
            "mean_injured": round(float(np.mean(ua)) if n_b else 0.0, 4),
            "cost_per_collision_vsl_only_m": round(float(np.mean(ka) * USDOT_VSL_2024_M) if n_b else 0.0, 3),
            "cost_per_collision_m": round(pt, 3),
            "cost_ci_lo_m": round(float(np.percentile(draws, 2.5)), 2),
            "cost_ci_hi_m": round(float(np.percentile(draws, 97.5)), 2),
        })

    # Strictly pre-2022 uniform cost & fatality weights (zero test-period leakage)
    if not by_p:
        raise NotReady("No Form 57 crash valuation rows found")
    pre22 = by_p.get("2015-2021") or next(iter(by_p.values()))
    return {
        "usdot_vsl_2024_m": USDOT_VSL_2024_M,
        "usdot_injury_floor_m": round(USDOT_INJURY_CONSERVATIVE_M, 4),
        "cost_per_collision_m": pre22["cost_per_collision_m"],
        "cost_per_collision_vsl_only_m": pre22["cost_per_collision_vsl_only_m"],
        "by_period": by_p,
        "by_speed_band": by_speed,
        "_band_boot_draws": band_boot_draws,
        "_band_killed_draws": band_killed_draws,
    }


def _recent_pre2022_closure_rate(conn: psycopg.Connection) -> float:
    """Leak-free pre-2022 4-year public at-grade closure rate (2017-12-31 -> 2021-12-31)."""
    row = conn.execute(
        """
        SELECT
            count(*)::int AS open_n,
            count(*) FILTER (WHERE b.is_open = FALSE)::int AS closed_n
        FROM mart.crossing_snapshots a
        LEFT JOIN mart.crossing_snapshots b
          ON b.crossing_id = a.crossing_id AND b.as_of_date = '2021-12-31'
        WHERE a.as_of_date = '2017-12-31'
          AND a.is_open AND a.crossing_type = 'Public' AND a.crossing_position = 'At Grade'
          AND a.latitude IS NOT NULL AND a.longitude IS NOT NULL
        """
    ).fetchone()
    return float(row[1]) / max(int(row[0]), 1)


def _public_vs_private_closure_rates(conn: psycopg.Connection) -> list[dict]:
    """Summary of public vs. private real-world at-grade closure rates across exact 2015-2021 and 2022-2025 windows."""
    out = []
    for label, start_d, end_d in (("2015-2021 (7 yr)", "2014-12-31", "2021-12-31"),
                                  ("2022-2025 (4 yr)", "2021-12-31", "2025-12-31")):
        if allocator.has_snapshot(conn, end_d):
            rows = conn.execute(
                """
                SELECT
                    a.crossing_type,
                    count(*)::int AS open_n,
                    count(*) FILTER (WHERE COALESCE(b.is_open, TRUE) = FALSE)::int AS closed_n
                FROM mart.crossing_snapshots a
                LEFT JOIN mart.crossing_snapshots b
                  ON b.crossing_id = a.crossing_id AND b.as_of_date = %s::date
                WHERE a.as_of_date = %s::date
                  AND a.is_open AND a.crossing_position = 'At Grade'
                  AND a.latitude IS NOT NULL AND a.longitude IS NOT NULL
                  AND a.crossing_type IN ('Public', 'Private')
                GROUP BY 1 ORDER BY 1 DESC
                """,
                (end_d, start_d),
            ).fetchall()
        else:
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

    # 3b. Pre-2022 Form 71 timetable-speed-band USDOT crash cost & fatalities per crossing (with bootstrap draws)
    valuation = _form57_crash_valuation(conn, seed=seed)
    band_boot_draws = valuation.pop("_band_boot_draws")
    band_killed_draws = valuation.pop("_band_killed_draws")
    speed_cost_map = {r["speed_band"]: r["cost_per_collision_m"] for r in valuation["by_speed_band"]}
    speed_killed_map = {r["speed_band"]: r["mean_killed"] for r in valuation["by_speed_band"]}
    default_cost_m = valuation["cost_per_collision_m"]
    default_killed = valuation["by_period"].get("2015-2021", next(iter(valuation["by_period"].values())))["mean_killed"]
    crossing_bands = [_speed_band(float(sp)) for sp in te["max_speed"]]
    crossing_cost_m = np.array([speed_cost_map.get(sb, default_cost_m) for sb in crossing_bands], dtype=float)
    crossing_killed = np.array([speed_killed_map.get(sb, default_killed) for sb in crossing_bands], dtype=float)
    bt_haz_usd_speed_m = float(np.dot(v_haz, crossing_cost_m))

    # Joint 3-source uncertainty propagation (B = 500):
    # In each draw, simultaneously resample crossings (multinomial), draw paired Triangular CMFs,
    # and draw bootstrapped Form 71 timetable-speed-band crash costs & fatality rates.
    joint_b = len(next(iter(band_boot_draws.values())))
    j_rng = np.random.default_rng(seed + 9999)
    joint_cmf_draws = [
        {
            code: (t.cmf if t.cmf_lo == t.cmf_hi else float(j_rng.triangular(t.cmf_lo, t.cmf, t.cmf_hi)))
            for code, t in allocator.TREATMENTS.items()
        }
        for _ in range(joint_b)
    ]
    band_idx_arr = np.array([{"< 25 mph": 0, "25-49 mph": 1, "50+ mph": 2}[b] for b in crossing_bands], dtype=int)
    band_cost_mat = np.column_stack([band_boot_draws["< 25 mph"], band_boot_draws["25-49 mph"], band_boot_draws["50+ mph"]])
    band_killed_mat = np.column_stack([band_killed_draws["< 25 mph"], band_killed_draws["25-49 mph"], band_killed_draws["50+ mph"]])

    def _joint_usd_diff_ci(
        ch_a: dict[int, str],
        ch_b: dict[int, str],
        tag: str,
    ) -> dict[str, float]:
        import zlib
        r_loc = np.random.default_rng(seed + 12000 + (zlib.crc32(tag.encode("utf-8")) % 100000))
        # Restrict strictly to active crossings (chosen + spillover receivers) for exact
        # lumped Multinomial resampling (zero approximation, ~190x faster than 127k bins).
        active_set: set[int] = set(ch_a) | set(ch_b)
        for ch in (ch_a, ch_b):
            for i, code in ch.items():
                if code == "closure":
                    alt_j, sf = spill_map.get(i, (-1, 0.0))
                    if alt_j >= 0 and sf > 0.0:
                        active_set.add(alt_j)
        nz = np.array(sorted(active_set), dtype=int)
        k = len(nz)
        if k == 0:
            return {"diff_lo_m": 0.0, "diff_hi_m": 0.0, "pct_lo": 0.0, "pct_hi": 0.0, "lives_lo": 0.0, "lives_hi": 0.0}
        idx_map = {int(g): loc for loc, g in enumerate(nz)}
        bands_k = band_idx_arr[nz]
        if k == n:
            W = r_loc.multinomial(n, np.full(n, 1.0 / n), size=joint_b)
        else:
            p_lump = np.empty(k + 1, dtype=float)
            p_lump[:k] = 1.0 / n
            p_lump[k] = float(n - k) / n
            W = r_loc.multinomial(n, p_lump, size=joint_b)[:, :k]

        def _compact_entries(ch: dict[int, str]):
            entries = []
            for i, code in ch.items():
                alt_j, sf = spill_map.get(i, (-1, 0.0)) if code == "closure" else (-1, 0.0)
                entries.append((
                    idx_map[i],
                    code,
                    float(y_test[i]),
                    idx_map[alt_j] if (alt_j >= 0 and sf > 0.0) else -1,
                    float(y_test[alt_j]) * sf if (alt_j >= 0 and sf > 0.0) else 0.0,
                ))
            return entries

        ent_a = _compact_entries(ch_a)
        ent_b = _compact_entries(ch_b)
        diffs_usd = np.empty(joint_b, dtype=float)
        pcts_usd = np.empty(joint_b, dtype=float)
        diffs_lives = np.empty(joint_b, dtype=float)
        va_k = np.empty(k, dtype=float)
        vb_k = np.empty(k, dtype=float)
        for bi in range(joint_b):
            cmf_d = joint_cmf_draws[bi]
            c_k = band_cost_mat[bi, bands_k]
            k_k = band_killed_mat[bi, bands_k]
            va_k.fill(0.0)
            for loc_i, code, yi, loc_j, spill_j in ent_a:
                va_k[loc_i] += yi * (1.0 - cmf_d[code])
                if loc_j >= 0:
                    va_k[loc_j] -= spill_j
            vb_k.fill(0.0)
            for loc_i, code, yi, loc_j, spill_j in ent_b:
                vb_k[loc_i] += yi * (1.0 - cmf_d[code])
                if loc_j >= 0:
                    vb_k[loc_j] -= spill_j
            wb = W[bi]
            sa = float(np.dot(wb, va_k * c_k))
            sb_ = float(np.dot(wb, vb_k * c_k))
            diffs_usd[bi] = sa - sb_
            pcts_usd[bi] = 100.0 * (sa / max(sb_, 1e-9) - 1.0)
            diffs_lives[bi] = float(np.dot(wb, (va_k - vb_k) * k_k))
        return {
            "diff_lo_m": round(float(np.percentile(diffs_usd, 2.5)), 1),
            "diff_hi_m": round(float(np.percentile(diffs_usd, 97.5)), 1),
            "pct_lo": round(float(np.percentile(pcts_usd, 2.5)), 1),
            "pct_hi": round(float(np.percentile(pcts_usd, 97.5)), 1),
            "lives_lo": round(float(np.percentile(diffs_lives, 2.5)), 1),
            "lives_hi": round(float(np.percentile(diffs_lives, 97.5)), 1),
        }

    # Track per-scenario crossing vectors & chosen sets for overlap & joint dollar-gap uncertainty
    scenario_vecs: dict[str, np.ndarray] = {}
    scenario_chosen: dict[str, dict[int, str]] = {}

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

        pvf = allocator.pv_factor()
        pv_net = allocator.eval_portfolio(ch, lam_eb, point_cmfs, pvf, spill_map)
        bt_net = allocator.eval_portfolio(ch, y_test, point_cmfs, 1.0, spill_map)
        bt_gross = allocator.eval_portfolio(ch, y_test, point_cmfs, 1.0, spill_map=None)

        v_m = allocator.portfolio_crossing_vector(n, ch, y_test, point_cmfs, spill_map)
        scenario_vecs[code_name] = v_m
        scenario_chosen[code_name] = ch
        bt_usd_speed_m = float(np.dot(v_m, crossing_cost_m))

        cl_idxs = [i for i, c in ch.items() if c == "closure"]
        n_cl = len(cl_idxs)
        diff = v_m - v_haz
        if n_cl == 0 or code_name == "min_pct_0":
            b_seed = seed + 1000 + int(budget_m)
        else:
            import zlib
            b_seed = seed + 4000 + (zlib.crc32(code_name.encode("utf-8")) % 100000)
        b_rng = np.random.default_rng(b_seed)
        boots = allocator.sparse_multinomial_bootstrap(b_rng, [diff], n, B=500)[0]
        mean_p = float(np.mean(p_te[cl_idxs])) if n_cl else 0.0
        mean_pct = float(np.mean(elig_pct_rank[cl_idxs])) if n_cl else 100.0
        mean_spd = float(np.nanmean(te["max_speed"][cl_idxs])) if n_cl and np.any(~np.isnan(te["max_speed"][cl_idxs])) else 0.0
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
            "bt_usd_speed_m": round(bt_usd_speed_m, 1),
            "gain_vs_haz_pct": round(100.0 * (bt_net / max(bt_haz, 1e-9) - 1.0), 1),
            "usd_gain_vs_haz_pct": round(100.0 * (bt_usd_speed_m / max(bt_haz_usd_speed_m, 1e-9) - 1.0), 1),
            "boot_lo": round(float(np.percentile(boots, 2.5)), 1),
            "boot_hi": round(float(np.percentile(boots, 97.5)), 1),
            "mean_pred_7yr_close_pct": round(100.0 * mean_p, 2),
            "mean_feas_percentile": round(mean_pct, 1),
            "mean_closure_speed_mph": round(mean_spd, 1),
            "real_2022_2025_closed": real_closed,
            "real_2022_2025_close_rate_pct": round(real_rate, 2),
            "real_close_lift_vs_elig": round(real_rate / max(elig_base_rate, 1e-6), 2) if n_cl else 0.0,
        }

    # 4. Pareto trade-off curve sweeping minimum historical closure-propensity cutoff
    pareto_curve: list[dict] = []
    pareto_curve.append(_eval_scenario("no_closures", "Engineering upgrades only (no closures)", "threshold", opts_noc, [], 100.0))

    for min_pct, lbl in (
        (90.0, "Top 10% closure propensity only"),
        (75.0, "Top 25% closure propensity (easiest quartile)"),
        (50.0, "Above-median closure propensity (top 50%)"),
        (25.0, "Top 75% closure propensity (drop bottom 25%)"),
        (0.0,  "Unconstrained closures (all eligible)"),
    ):
        allowed = {int(i) for i in elig_idxs if elig_pct_rank[i] >= min_pct}
        opts_t = [o for o in opts_full if o[1] != "closure" or o[0] in allowed]
        pairs_t = [(a, b) for a, b in pairs_full if a in allowed and b in allowed]
        pareto_curve.append(_eval_scenario(f"min_pct_{int(min_pct)}", lbl, "threshold", opts_t, pairs_t, min_pct))

    # 5. Propensity-weighted MIP & Realistic Two-Stage Closure-Attempt Model:
    #    - Recalibrated strictly to pre-2022 4-yr rate (2.87%, zero look-ahead),
    #    - Half-rate sensitivity (1.43%, testing 2x closure slowdown without leaking 2022-2025),
    #    - Active-outreach benchmark (25% mean conditional success rate if agency actively negotiates).
    opts_rel = [
        (i, c, cost, ben * (float(p_te[i]) / max(mean_p_elig, 1e-6))) if c == "closure" else (i, c, cost, ben)
        for i, c, cost, ben in opts_full
    ]
    weighted_rel = _eval_scenario(
        "prop_weighted_rel",
        "Propensity-weighted MIP (benefit x relative propensity)",
        "weighted", opts_rel, pairs_full, None,
    )

    rate_pre22_4yr = _recent_pre2022_closure_rate(conn)
    rate_pre22_pct = round(100.0 * rate_pre22_4yr, 2)
    rate_half_pct = round(100.0 * 0.5 * rate_pre22_4yr, 2)
    p_4yr_raw = 1.0 - np.power(np.clip(1.0 - p_te, 1e-9, 1.0), 4.0 / 7.0)
    elig_mask = np.zeros(n, dtype=bool)
    elig_mask[elig_idxs] = True

    def _eval_two_stage(
        code_name: str,
        label: str,
        target_rate: float,
        *,
        cal_mask: np.ndarray | None = None,
        attempt_cost_k: float = DEFAULT_ATTEMPT_COST_K,
    ) -> dict:
        p_cal = recalibrate_probabilities(p_4yr_raw, target_rate, mask=cal_mask)
        opts_2s, fb_map = build_two_stage_options(opts_full, p_cal, attempt_cost_k=attempt_cost_k)
        ch, cost, mip_obj = allocator.solve_mckp_mip(opts_2s, bk, pairs_full)
        gr_ch, gr_cost, gr_ben = allocator.solve_mckp_greedy(opts_2s, bk, pairs_full)
        if gr_ben > mip_obj:
            ch, cost = gr_ch, gr_cost

        pvf = allocator.pv_factor()
        pv_net = 0.0
        bt_net = 0.0
        vec = np.zeros(n, dtype=float)
        attempt_idxs: list[int] = []
        for i, c in ch.items():
            if c.startswith("attempt:"):
                attempt_idxs.append(i)
                fb_code, pi = fb_map[(i, c)]
                alt_j, sf = spill_map.get(i, (-1, 0.0))
                pv_cl = (lam_eb[i] - (0.0 if alt_j < 0 else lam_eb[alt_j] * sf)) * pvf
                bt_cl_i = y_test[i]
                bt_cl_j = 0.0 if alt_j < 0 else y_test[alt_j] * sf
                pv_fb = lam_eb[i] * (1.0 - point_cmfs[fb_code]) * pvf if fb_code else 0.0
                bt_fb = y_test[i] * (1.0 - point_cmfs[fb_code]) if fb_code else 0.0
                pv_net += pi * pv_cl + (1.0 - pi) * pv_fb
                bt_net += pi * (bt_cl_i - bt_cl_j) + (1.0 - pi) * bt_fb
                vec[i] += pi * bt_cl_i + (1.0 - pi) * bt_fb
                if alt_j >= 0 and sf > 0.0:
                    vec[alt_j] -= pi * bt_cl_j
            else:
                pv_net += lam_eb[i] * (1.0 - point_cmfs[c]) * pvf
                gain = y_test[i] * (1.0 - point_cmfs[c])
                bt_net += gain
                vec[i] += gain

        bt_usd_speed_m = float(np.dot(vec, crossing_cost_m))
        n_att = len(attempt_idxs)
        diff = vec - v_haz
        if n_att == 0:
            b_seed = seed + 1000 + int(budget_m)
        else:
            import zlib
            b_seed = seed + 4000 + (zlib.crc32(code_name.encode("utf-8")) % 100000)
        b_rng = np.random.default_rng(b_seed)
        boots = allocator.sparse_multinomial_bootstrap(b_rng, [diff], n, B=500)[0]

        exp_closures = float(np.sum(p_cal[attempt_idxs])) if n_att else 0.0
        mean_p_att = float(np.mean(p_cal[attempt_idxs])) if n_att else 0.0
        mean_pct_att = float(np.mean(elig_pct_rank[attempt_idxs])) if n_att else 100.0
        real_closed = int(np.sum(te["closed"][attempt_idxs])) if n_att else 0
        real_rate = 100.0 * real_closed / max(n_att, 1) if n_att else 0.0
        elig_base_rate = 100.0 * float(np.mean(te["closed"][elig_idxs]))
        return {
            "code": code_name,
            "label": label,
            "kind": "two_stage",
            "target_4yr_rate_pct": round(100.0 * target_rate, 2),
            "attempt_cost_k": attempt_cost_k,
            "crossings": len(ch),
            "closures": n_att,                      # closure attempts selected
            "expected_closures": round(exp_closures, 2),
            "spend_m": round(cost / 1000.0, 2),
            "pv_net": round(pv_net, 1),
            "bt_net": round(bt_net, 1),
            "bt_usd_speed_m": round(bt_usd_speed_m, 1),
            "gain_vs_haz_pct": round(100.0 * (bt_net / max(bt_haz, 1e-9) - 1.0), 1),
            "usd_gain_vs_haz_pct": round(100.0 * (bt_usd_speed_m / max(bt_haz_usd_speed_m, 1e-9) - 1.0), 1),
            "boot_lo": round(float(np.percentile(boots, 2.5)), 1),
            "boot_hi": round(float(np.percentile(boots, 97.5)), 1),
            "mean_pred_4yr_close_pct": round(100.0 * mean_p_att, 2),
            "mean_feas_percentile": round(mean_pct_att, 1),
            "real_2022_2025_closed": real_closed,
            "real_2022_2025_close_rate_pct": round(real_rate, 2),
            "real_close_lift_vs_elig": round(real_rate / max(elig_base_rate, 1e-6), 2) if n_att else 0.0,
        }

    two_stage_pre22 = _eval_two_stage(
        "two_stage_pre22",
        f"Two-stage attempt -> fallback (2018-2021 rate: {rate_pre22_pct:.2f}%)",
        rate_pre22_4yr,
    )
    two_stage_half = _eval_two_stage(
        "two_stage_half",
        f"Two-stage attempt -> fallback (half-rate sensitivity: {rate_half_pct:.2f}%)",
        0.5 * rate_pre22_4yr,
    )
    two_stage_active25 = _eval_two_stage(
        "two_stage_active25",
        "Two-stage attempt -> fallback (active outreach scenario: 25% eligible)",
        0.25,
        cal_mask=elig_mask,
    )
    weighted_models = [weighted_rel, two_stage_pre22, two_stage_half, two_stage_active25]

    # 5b. Severity-weighted (dollars / lives-saved) MIP variant: maximize avoided USDOT societal
    #     crash costs using pre-2022 timetable-speed severity weights instead of unweighted collisions!
    pvf = allocator.pv_factor()
    opts_sev: list[tuple[int, str, float, float]] = []
    for i, c, cost, ben in opts_full:
        if c == "closure":
            alt_j, sf = spill_map.get(i, (-1, 0.0))
            div_usd = 0.0 if alt_j < 0 else float(lam_eb[alt_j]) * sf * float(crossing_cost_m[alt_j])
            net_usd = (float(lam_eb[i]) * float(crossing_cost_m[i]) - div_usd) * pvf
            if net_usd > 0.0:
                opts_sev.append((i, c, cost, net_usd))
        else:
            opts_sev.append((i, c, cost, ben * float(crossing_cost_m[i])))

    sev_mip = _eval_scenario(
        "severity_weighted_mip",
        "Severity-weighted MIP (maximize avoided USDOT crash dollars)",
        "severity", opts_sev, pairs_full, None,
    )
    uncon_ch = scenario_chosen["min_pct_0"]
    sev_ch = scenario_chosen["severity_weighted_mip"]
    sev_overlap_pct = round(100.0 * len(set(uncon_ch) & set(sev_ch)) / max(len(uncon_ch), 1), 1)
    uncon_all_spd = float(np.nanmean(te["max_speed"][list(uncon_ch)]))
    sev_all_spd = float(np.nanmean(te["max_speed"][list(sev_ch)]))
    sev_vs_col_usd_diff = round(sev_mip["bt_usd_speed_m"] - pareto_curve[-1]["bt_usd_speed_m"], 1)
    sev_vs_col_usd_pct = round(
        100.0 * (sev_mip["bt_usd_speed_m"] / max(pareto_curve[-1]["bt_usd_speed_m"], 1e-9) - 1.0), 1
    )
    sev_vs_haz_joint = _joint_usd_diff_ci(sev_ch, haz_ch, "sev_vs_haz")
    sev_vs_col_joint = _joint_usd_diff_ci(sev_ch, uncon_ch, "sev_vs_col")
    severity_objective_variant = {
        **sev_mip,
        "bt_haz_usd_speed_m": round(bt_haz_usd_speed_m, 1),
        "col_mip_bt_usd_speed_m": pareto_curve[-1]["bt_usd_speed_m"],
        "col_mip_mean_speed_mph": round(uncon_all_spd, 1),
        "sev_mip_mean_speed_mph": round(sev_all_spd, 1),
        "crossing_overlap_with_col_mip_pct": sev_overlap_pct,
        "usd_gain_vs_col_mip_m": sev_vs_col_usd_diff,
        "usd_gain_vs_col_mip_pct": sev_vs_col_usd_pct,
        "usd_gain_vs_col_joint_lo_m": sev_vs_col_joint["diff_lo_m"],
        "usd_gain_vs_col_joint_hi_m": sev_vs_col_joint["diff_hi_m"],
        "usd_gain_vs_haz_joint_pct_lo": sev_vs_haz_joint["pct_lo"],
        "usd_gain_vs_haz_joint_pct_hi": sev_vs_haz_joint["pct_hi"],
        "usd_gain_vs_haz_joint_diff_lo_m": sev_vs_haz_joint["diff_lo_m"],
        "usd_gain_vs_haz_joint_diff_hi_m": sev_vs_haz_joint["diff_hi_m"],
    }

    # 6. Feature odds ratios with human-readable units (sorted by absolute standardized effect)
    odds_ratios = []
    for idx, fname in enumerate(model.feature_names):
        lbl, unit, delta = FEATURE_SPEC.get(fname, (fname, "per unit", 1.0))
        odds_ratios.append({
            "feature": fname,
            "label": lbl,
            "unit": unit,
            "coef_raw": round(float(model.coef_raw[idx]), 4),
            "odds_ratio": round(float(np.exp(model.coef_raw[idx] * delta)), 2),
            "std_effect": round(float(model.coef_std[idx]), 3),
        })
    odds_ratios.sort(key=lambda r: -abs(r["std_effect"]))

    # 7. USDOT 2024 crash valuation (both uniform AND speed-adjusted!)
    cost_per_col_m = valuation["cost_per_collision_m"]
    cost_vsl_only_m = valuation["cost_per_collision_vsl_only_m"]

    uncon = pareto_curve[-1]
    easy25 = next(r for r in pareto_curve if r["code"] == "min_pct_75")
    med50 = next(r for r in pareto_curve if r["code"] == "min_pct_50")
    noc = pareto_curve[0]
    w_rel = weighted_rel
    gap_prop = round(uncon["bt_net"] - w_rel["bt_net"], 1)
    gap_easy = round(uncon["bt_net"] - easy25["bt_net"], 1)
    gap_prop_spd_m = round(uncon["bt_usd_speed_m"] - w_rel["bt_usd_speed_m"], 1)
    gap_easy_spd_m = round(uncon["bt_usd_speed_m"] - easy25["bt_usd_speed_m"], 1)
    gap_prop_joint = _joint_usd_diff_ci(scenario_chosen["min_pct_0"], scenario_chosen["prop_weighted_rel"], "gap_prop")
    gap_easy_joint = _joint_usd_diff_ci(scenario_chosen["min_pct_0"], scenario_chosen["min_pct_75"], "gap_easy")
    uncon_vs_haz_joint = _joint_usd_diff_ci(scenario_chosen["min_pct_0"], haz_ch, "uncon_vs_haz")
    v_uncon = scenario_vecs["min_pct_0"]
    v_prop = scenario_vecs["prop_weighted_rel"]
    v_easy = scenario_vecs["min_pct_75"]
    gap_prop_lives_uniform = round(gap_prop * default_killed, 1)
    gap_prop_lives_speed = round(float(np.dot(v_uncon - v_prop, crossing_killed)), 1)
    gap_easy_lives_speed = round(float(np.dot(v_uncon - v_easy, crossing_killed)), 1)
    uncon_vs_haz_lives_speed = round(float(np.dot(v_uncon - v_haz, crossing_killed)), 1)
    n_hard_closures = max(uncon["closures"] - w_rel["closures"], 1)
    usd_per_hard_closure_k = round(1000.0 * gap_prop_spd_m / n_hard_closures, 0)
    usd_per_hard_closure_lo_k = round(1000.0 * gap_prop_joint["diff_lo_m"] / n_hard_closures, 0)
    usd_per_hard_closure_hi_k = round(1000.0 * gap_prop_joint["diff_hi_m"] / n_hard_closures, 0)

    # 7b. Strictly state-level aggregate map of the incentive gap (no crossing-level detail!)
    uncon_cl_set = {i for i, c in scenario_chosen["min_pct_0"].items() if c == "closure"}
    prop_cl_set = {i for i, c in scenario_chosen["prop_weighted_rel"].items() if c == "closure"}
    dropped_hard_set = uncon_cl_set - prop_cl_set
    # Net speed-adjusted crash dollars of each individual dropped hard closure (net of its own diversion)
    dropped_hard_usd_by_state: dict[str, float] = {}
    for i in dropped_hard_set:
        st_i = te["state"][i]
        alt_j, sf = spill_map.get(i, (-1, 0.0))
        net_u = float(y_test[i]) * float(crossing_cost_m[i]) - (
            0.0 if alt_j < 0 else float(y_test[alt_j]) * sf * float(crossing_cost_m[alt_j])
        )
        dropped_hard_usd_by_state[st_i] = dropped_hard_usd_by_state.get(st_i, 0.0) + net_u

    st_buckets: dict[str, dict[str, float]] = {}
    for idx_i, st_i in enumerate(te["state"]):
        b = st_buckets.setdefault(st_i, {
            "uncon_closures": 0,
            "prop_weighted_closures": 0,
            "hard_closures_dropped": 0,
            "net_gap_collisions": 0.0,
            "net_gap_usd_m": 0.0,
            "net_gap_lives": 0.0,
        })
        if idx_i in uncon_cl_set:
            b["uncon_closures"] += 1
        if idx_i in prop_cl_set:
            b["prop_weighted_closures"] += 1
        if idx_i in dropped_hard_set:
            b["hard_closures_dropped"] += 1
        dv_i = float(v_uncon[idx_i] - v_prop[idx_i])
        if dv_i != 0.0:
            b["net_gap_collisions"] += dv_i
            b["net_gap_usd_m"] += dv_i * float(crossing_cost_m[idx_i])
            b["net_gap_lives"] += dv_i * float(crossing_killed[idx_i])

    state_gap_summary = sorted(
        [
            {
                "state": st,
                "uncon_closures": int(v["uncon_closures"]),
                "prop_weighted_closures": int(v["prop_weighted_closures"]),
                "hard_closures_dropped": int(v["hard_closures_dropped"]),
                "hard_closures_usd_m": round(dropped_hard_usd_by_state.get(st, 0.0), 2),
                "net_gap_collisions": round(v["net_gap_collisions"], 2),
                "net_gap_usd_m": round(v["net_gap_usd_m"], 2),
                "net_gap_lives": round(v["net_gap_lives"], 2),
            }
            for st, v in st_buckets.items()
            if st != "UNKNOWN"
        ],
        key=lambda r: -r["hard_closures_usd_m"],
    )

    payload = {
        "source_crossing_run_id": int(src_run_id),
        "data_as_of": str(data_as_of),
        "budget_m": budget_m,
        "train_window": "2015-2021 (2014-12-31 open public at-grade)",
        "test_window": "2022-2025 (2021-12-31 open public at-grade)",
        "n_train": int(len(tr["closed"])),
        "closed_train": int(np.sum(tr["closed"])),
        "train_close_rate_pct": round(100.0 * float(np.mean(tr["closed"])), 2),
        "pre22_4yr_close_rate_pct": rate_pre22_pct,
        "half_pre22_4yr_close_rate_pct": rate_half_pct,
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
        "bt_haz_usd_speed_m": round(bt_haz_usd_speed_m, 1),
        "pareto_curve": pareto_curve,
        "weighted_models": weighted_models,
        "severity_objective_variant": severity_objective_variant,
        "valuation": valuation,
        "state_gap_summary": state_gap_summary,
        "policy_gap": {
            "unconstrained_bt_net": uncon["bt_net"],
            "prop_weighted_bt_net": w_rel["bt_net"],
            "two_stage_pre22_bt_net": two_stage_pre22["bt_net"],
            "two_stage_active25_bt_net": two_stage_active25["bt_net"],
            "above_median_bt_net": med50["bt_net"],
            "easiest_25pct_bt_net": easy25["bt_net"],
            "no_closures_bt_net": noc["bt_net"],
            "gap_uncon_vs_prop_weighted": gap_prop,
            "gap_uncon_vs_prop_weighted_usd_m": round(gap_prop * cost_per_col_m, 1),
            "gap_uncon_vs_prop_weighted_vsl_only_m": round(gap_prop * cost_vsl_only_m, 1),
            "gap_uncon_vs_prop_weighted_speed_usd_m": gap_prop_spd_m,
            "gap_uncon_vs_prop_weighted_joint_ci_lo_m": gap_prop_joint["diff_lo_m"],
            "gap_uncon_vs_prop_weighted_joint_ci_hi_m": gap_prop_joint["diff_hi_m"],
            "gap_uncon_vs_prop_weighted_lives_uniform": gap_prop_lives_uniform,
            "gap_uncon_vs_prop_weighted_lives_speed": gap_prop_lives_speed,
            "gap_uncon_vs_prop_weighted_lives_ci_lo": gap_prop_joint["lives_lo"],
            "gap_uncon_vs_prop_weighted_lives_ci_hi": gap_prop_joint["lives_hi"],
            "incremental_hard_closures": int(n_hard_closures),
            "usd_per_hard_closure_k": int(usd_per_hard_closure_k),
            "usd_per_hard_closure_ci_lo_k": int(usd_per_hard_closure_lo_k),
            "usd_per_hard_closure_ci_hi_k": int(usd_per_hard_closure_hi_k),
            "gap_uncon_vs_easiest25": gap_easy,
            "gap_uncon_vs_easiest25_usd_m": round(gap_easy * cost_per_col_m, 1),
            "gap_uncon_vs_easiest25_speed_usd_m": gap_easy_spd_m,
            "gap_uncon_vs_easiest25_joint_ci_lo_m": gap_easy_joint["diff_lo_m"],
            "gap_uncon_vs_easiest25_joint_ci_hi_m": gap_easy_joint["diff_hi_m"],
            "gap_uncon_vs_easiest25_lives_speed": gap_easy_lives_speed,
            "gap_uncon_vs_easiest25_lives_ci_lo": gap_easy_joint["lives_lo"],
            "gap_uncon_vs_easiest25_lives_ci_hi": gap_easy_joint["lives_hi"],
            "uncon_vs_haz_lives_speed": uncon_vs_haz_lives_speed,
            "uncon_vs_haz_lives_ci_lo": uncon_vs_haz_joint["lives_lo"],
            "uncon_vs_haz_lives_ci_hi": uncon_vs_haz_joint["lives_hi"],
            "gap_uncon_vs_above_median": round(uncon["bt_net"] - med50["bt_net"], 1),
            "uncon_mean_closure_speed_mph": uncon["mean_closure_speed_mph"],
            "prop_weighted_mean_closure_speed_mph": w_rel["mean_closure_speed_mph"],
            "share_captured_by_prop_weighted_pct": round(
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
