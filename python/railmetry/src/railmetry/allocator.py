"""Budget-constrained crossing safety capital allocator (Multiple-Choice Knapsack MIP).

Connects our leak-free Stage 4 crossing risk model to capital-spending optimization:
  1. Highway Safety Manual (HSM) Empirical Bayes shrinkage blends NB prior predictions with
     each crossing's 7-year training crash history to guard against regression to the mean.
  2. Calibration is checked explicitly by risk decile and top 1% on held-out 2022-2025 collisions.
  3. Published FHWA CMF Clearinghouse treatment reductions (1 - CMF) and 25-year lifecycle costs
     (CapEx + PV of ongoing O&M) are matched on the same discounted time horizon.
  4. Exact Multiple-Choice Knapsack MIP (SciPy/HiGHS) with pairwise no-orphan closure constraints
     is compared against incremental-efficiency greedy, a Section 130 / USDOT-style hazard ranking,
     and naive exposure-only gates across a $10M-$500M lifecycle budget frontier.
  5. Monte Carlo resampling over published CMF uncertainty ranges quantifies portfolio stability.
  6. Only aggregate results (frontiers, treatment mix, state/device rollups, stability) are
     persisted for public display—never a crossing-by-crossing "underprotected" hit list.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date

import numpy as np
import psycopg
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import csc_matrix
from scipy.spatial import cKDTree

from railmetry.sources.base import NotReady

log = logging.getLogger("railmetry")

EARTH_RADIUS_MI = 3958.8
DEFAULT_HORIZON_YEARS = 25
DEFAULT_DISCOUNT_RATE = 0.03
DEFAULT_BUDGETS_M = (5, 10, 25, 50, 75, 100, 200, 350, 500)


def pv_factor(years: int = DEFAULT_HORIZON_YEARS, rate: float = DEFAULT_DISCOUNT_RATE) -> float:
    """Present-value annuity factor sum_{t=1}^T (1 + r)^-t."""
    if rate <= 0:
        return float(years)
    return (1.0 - (1.0 + rate) ** (-years)) / rate


@dataclass(frozen=True)
class Treatment:
    code: str
    label: str
    cmf: float          # multiplier on crashes (0.22 => 78% reduction)
    cmf_lo: float       # lower CMF bound (stronger reduction) for Monte Carlo
    cmf_hi: float       # upper CMF bound (weaker reduction) for Monte Carlo
    capex_k: float      # upfront capital cost ($K)
    om_k_yr: float      # incremental annual O&M ($K/yr)
    source: str

    def lifecycle_cost_k(self, years: int = DEFAULT_HORIZON_YEARS, rate: float = DEFAULT_DISCOUNT_RATE) -> float:
        return self.capex_k + max(self.om_k_yr, 0.0) * pv_factor(years, rate)


# Published FHWA CMF Clearinghouse / USDOT Rail-Highway Crossing Handbook illustrative ranges.
# All treatments use (1 - CMF) as expected fractional reduction in collisions.
TREATMENTS: dict[str, Treatment] = {
    "fls": Treatment(
        code="fls", label="Flashing lights (from passive)",
        cmf=0.50, cmf_lo=0.40, cmf_hi=0.60, capex_k=250.0, om_k_yr=5.0,
        source="FHWA CMF Clearinghouse / Rail-Highway Crossing Handbook",
    ),
    "gates_passive": Treatment(
        code="gates_passive", label="2-quad gates + FLS (from passive)",
        cmf=0.22, cmf_lo=0.15, cmf_hi=0.32, capex_k=400.0, om_k_yr=10.0,
        source="FHWA CMF Clearinghouse (passive to gates)",
    ),
    "gates_fls": Treatment(
        code="gates_fls", label="Add 2-quad gates (from FLS)",
        cmf=0.33, cmf_lo=0.25, cmf_hi=0.45, capex_k=250.0, om_k_yr=5.0,
        source="FHWA CMF Clearinghouse (FLS to gates)",
    ),
    "gates_4q": Treatment(
        code="gates_4q", label="4-quad / median barrier (from 2-quad gates)",
        cmf=0.50, cmf_lo=0.35, cmf_hi=0.65, capex_k=350.0, om_k_yr=6.0,
        source="FRA / FHWA 4-quadrant & median-barrier evaluations",
    ),
    "preemption": Treatment(
        code="preemption", label="Traffic-signal preemption / pre-signals",
        cmf=0.75, cmf_lo=0.65, cmf_hi=0.85, capex_k=150.0, om_k_yr=3.0,
        source="FHWA / NCHRP intersection preemption guidance (illustrative range)",
    ),
    "closure": Treatment(
        code="closure", label="Crossing closure + barricade (low-AADT redundant)",
        cmf=0.00, cmf_lo=0.00, cmf_hi=0.00, capex_k=100.0, om_k_yr=0.0,
        source="Exact elimination (CMF = 0); eligible only if AADT <= 500 & neighbor <= 0.5 mi",
    ),
}

PASSIVE_WD = {"Crossbucks", "Stop signs", "No signs or signals", "Other signs or signals"}
FLS_WD = {"Flashing lights", "Highway signals, bells", "Special Active Warning Devices"}
GATED_2Q_WD = {"All other Gates"}


def empirical_bayes_rate(pred_nb: np.ndarray, y_train: np.ndarray, theta: float,
                         train_years: int = 7) -> np.ndarray:
    """Highway Safety Manual Empirical Bayes shrinkage combining NB prior with site crash history."""
    mu_train = train_years * np.maximum(pred_nb, 0.0)
    w = 1.0 / (1.0 + mu_train / max(theta, 1e-6))
    return w * pred_nb + (1.0 - w) * (y_train / float(train_years))


def compute_calibration(pred_yr: np.ndarray, y_test: np.ndarray, test_years: int = 4) -> dict:
    """Compute overall ratio, Poisson deviance, top-1/5/10% capture, and decile calibration."""
    pred_tot = test_years * np.maximum(pred_yr, 0.0)
    obs_tot = float(np.sum(y_test))
    n = len(y_test)
    m = np.maximum(pred_tot, 1e-9)
    safe_y = np.maximum(y_test, 1e-12)
    dev = float(2.0 * np.mean(np.where(y_test > 0, y_test * np.log(safe_y / m), 0.0) - (y_test - m)))

    order = np.argsort(-pred_yr, kind="mergesort")
    caps = {}
    for p in (0.01, 0.05, 0.10):
        k = int(np.ceil(p * n))
        caps[f"top{int(100*p)}"] = float(np.sum(y_test[order[:k]]) / obs_tot) if obs_tot > 0 else 0.0

    # Deciles (1 = lowest predicted risk, 10 = highest)
    asc = np.argsort(pred_yr, kind="mergesort")
    splits = np.array_split(asc, 10)
    deciles = []
    for idx_d, chunk in enumerate(splits, start=1):
        p_sum = float(np.sum(pred_tot[chunk]))
        o_sum = int(np.sum(y_test[chunk]))
        deciles.append({
            "decile": idx_d, "n": int(len(chunk)),
            "pred": round(p_sum, 1), "obs": o_sum,
            "ratio": round(p_sum / max(o_sum, 1), 3),
        })
    k1 = int(np.ceil(0.01 * n))
    top1_p = float(np.sum(pred_tot[order[:k1]]))
    top1_o = int(np.sum(y_test[order[:k1]]))
    return {
        "pred_total": round(float(np.sum(pred_tot)), 1),
        "obs_total": int(obs_tot),
        "ratio": round(float(np.sum(pred_tot)) / max(obs_tot, 1.0), 3),
        "poisson_deviance": round(dev, 4),
        "capture": {k: round(100.0 * v, 2) for k, v in caps.items()},
        "top1_pred": round(top1_p, 1),
        "top1_obs": top1_o,
        "top1_ratio": round(top1_p / max(top1_o, 1), 3),
        "deciles": deciles,
    }


def nearest_neighbor_miles(lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Exact great-circle distance (miles) and index of nearest other crossing using 3D cKDTree."""
    lat_r = np.radians(lat)
    lon_r = np.radians(lon)
    xyz = np.column_stack([
        np.cos(lat_r) * np.cos(lon_r),
        np.cos(lat_r) * np.sin(lon_r),
        np.sin(lat_r),
    ])
    tree = cKDTree(xyz)
    chord, idx = tree.query(xyz, k=2)
    # Convert 3D unit-sphere chord length d to central angle 2*arcsin(d/2)
    d_mi = EARTH_RADIUS_MI * 2.0 * np.arcsin(np.clip(chord[:, 1] / 2.0, 0.0, 1.0))
    return d_mi, idx[:, 1]


def build_options(
    lam_eb: np.ndarray,
    wd_codes: list[str],
    highway_near: list[str | None],
    aadt: np.ndarray,
    nn_miles: np.ndarray,
    nn_idx: np.ndarray,
    *,
    cmf_override: dict[str, float] | None = None,
    years: int = DEFAULT_HORIZON_YEARS,
    rate: float = DEFAULT_DISCOUNT_RATE,
    closure_max_aadt: float = 500.0,
    closure_max_mi: float = 0.5,
    allow_closure: bool = True,
) -> tuple[list[tuple[int, str, float, float]], list[tuple[int, int]]]:
    """Build eligible (crossing_idx, treatment_code, lifecycle_cost_k, pv_collisions_prevented)
    options plus isolated closure-pair constraints (i, j) so a mutually-dependent pair cannot
    both be closed.
    """
    pvf = pv_factor(years, rate)
    costs = {k: t.lifecycle_cost_k(years, rate) for k, t in TREATMENTS.items()}
    cmfs = {k: (cmf_override[k] if cmf_override and k in cmf_override else t.cmf) for k, t in TREATMENTS.items()}

    n = len(lam_eb)
    closure_eligible = np.zeros(n, dtype=bool)
    options: list[tuple[int, str, float, float]] = []

    for i in range(n):
        lam = float(lam_eb[i])
        if lam <= 0.0:
            continue
        wd = wd_codes[i] or ""
        near = (highway_near[i] == "Yes")

        if wd in PASSIVE_WD:
            for code in ("fls", "gates_passive"):
                options.append((i, code, costs[code], lam * (1.0 - cmfs[code]) * pvf))
        elif wd in FLS_WD:
            options.append((i, "gates_fls", costs["gates_fls"], lam * (1.0 - cmfs["gates_fls"]) * pvf))
            if near:
                options.append((i, "preemption", costs["preemption"], lam * (1.0 - cmfs["preemption"]) * pvf))
        elif wd in GATED_2Q_WD:
            options.append((i, "gates_4q", costs["gates_4q"], lam * (1.0 - cmfs["gates_4q"]) * pvf))
            if near:
                options.append((i, "preemption", costs["preemption"], lam * (1.0 - cmfs["preemption"]) * pvf))

        if allow_closure and (not np.isnan(aadt[i])) and aadt[i] <= closure_max_aadt and nn_miles[i] <= closure_max_mi:
            closure_eligible[i] = True
            options.append((i, "closure", costs["closure"], lam * (1.0 - cmfs["closure"]) * pvf))

    # Pairwise no-orphan closure guard: if i and j are each other's nearest neighbor and both
    # are closure-eligible, forbid closing both simultaneously.
    orphan_pairs: list[tuple[int, int]] = []
    if allow_closure:
        for i in range(n):
            if not closure_eligible[i]:
                continue
            j = int(nn_idx[i])
            if i < j and closure_eligible[j] and int(nn_idx[j]) == i:
                orphan_pairs.append((i, j))

    return options, orphan_pairs


def eval_portfolio(chosen: dict[int, str], counts_or_rates: np.ndarray,
                   cmfs: dict[str, float], scale: float = 1.0) -> float:
    """Evaluate a fixed portfolio {crossing_idx: treatment_code} against any count/rate vector."""
    return float(sum(counts_or_rates[i] * (1.0 - cmfs[code]) * scale for i, code in chosen.items()))


def solve_mckp_greedy(
    options: list[tuple[int, str, float, float]],
    budget_k: float,
    orphan_pairs: list[tuple[int, int]] | None = None,
) -> tuple[dict[int, str], float, float]:
    """Incremental-efficiency greedy solver for Multiple-Choice Knapsack (Dyer-Zemel hull).

    Returns (chosen_by_crossing, total_cost_k, total_prevented).
    """
    by_i: dict[int, list[tuple[str, float, float]]] = {}
    for i, code, cost, ben in options:
        if ben > 0 and cost > 0:
            by_i.setdefault(i, []).append((code, cost, ben))

    # Build upper convex hull per crossing: list of incremental steps (ratio, i, from_code, to_code, d_cost, d_ben)
    steps: list[tuple[float, int, str | None, str, float, float]] = []
    for i, opts in by_i.items():
        # Sort by cost asc, benefit desc; drop dominated options (higher cost, <= benefit)
        opts.sort(key=lambda x: (x[1], -x[2]))
        hull: list[tuple[str | None, float, float]] = [(None, 0.0, 0.0)]
        for code, c, b in opts:
            if b <= hull[-1][2]:
                continue
            while len(hull) >= 2:
                _, c0, b0 = hull[-2]
                _, c1, b1 = hull[-1]
                # Keep upper convex hull: slope (b1-b0)/(c1-c0) must exceed (b-b1)/(c-c1)
                if (b1 - b0) * (c - c1) <= (b - b1) * (c1 - c0):
                    hull.pop()
                else:
                    break
            hull.append((code, c, b))
        for idx in range(1, len(hull)):
            prev_code, c0, b0 = hull[idx - 1]
            code, c1, b1 = hull[idx]
            dc, db = c1 - c0, b1 - b0
            steps.append((db / dc, i, prev_code, code, dc, db))

    steps.sort(key=lambda x: -x[0])

    # Mutual-exclusion map for orphan closure pairs
    blocked_partner: dict[int, set[int]] = {}
    for i, j in (orphan_pairs or ()):
        blocked_partner.setdefault(i, set()).add(j)
        blocked_partner.setdefault(j, set()).add(i)

    chosen: dict[int, str] = {}
    spent = 0.0
    total_ben = 0.0
    for _, i, prev_code, code, dc, db in steps:
        if chosen.get(i) != prev_code:
            continue
        if spent + dc > budget_k + 1e-9:
            continue
        if code == "closure":
            if any(chosen.get(p) == "closure" for p in blocked_partner.get(i, ())):
                continue
        chosen[i] = code
        spent += dc
        total_ben += db
    return chosen, spent, total_ben


def solve_mckp_mip(
    options: list[tuple[int, str, float, float]],
    budget_k: float,
    orphan_pairs: list[tuple[int, int]] | None = None,
    candidate_multiplier: float = 1.35,
) -> tuple[dict[int, str], float, float]:
    """Exact Multiple-Choice Knapsack MIP solved with SciPy HiGHS.

    Pre-filters to the top-efficiency crossing pool (>= `candidate_multiplier`x budget in candidate
    spend, min 2,000 crossings) and solves to <= 0.05% MIP relative gap with HiGHS.
    """
    if not options or budget_k <= 0:
        return {}, 0.0, 0.0

    # Group by crossing and sort crossings by their maximum benefit-per-dollar
    by_i: dict[int, list[tuple[str, float, float]]] = {}
    for i, code, cost, ben in options:
        if ben > 0 and cost > 0:
            by_i.setdefault(i, []).append((code, cost, ben))

    ranked = sorted(by_i.items(), key=lambda kv: -max(b / c for _, c, b in kv[1]))
    kept_ids: set[int] = set()
    cum_min_cost = 0.0
    for i, opts in ranked:
        kept_ids.add(i)
        cum_min_cost += min(c for _, c, _ in opts)
        if cum_min_cost >= budget_k * candidate_multiplier and len(kept_ids) >= 2000:
            break

    vars_list: list[tuple[int, str, float, float]] = []
    for i in sorted(kept_ids):
        for code, cost, ben in by_i[i]:
            vars_list.append((i, code, cost, ben))

    m = len(vars_list)
    c_obj = np.array([-b for _, _, _, b in vars_list], dtype=float)
    costs = np.array([c for _, _, c, _ in vars_list], dtype=float)

    # Sparse constraint matrix:
    #   Row 0: budget constraint sum(cost * x) <= budget_k
    #   Rows 1..G: multiple-choice sum_{k in E(i)} x_{i,k} <= 1 for each crossing with >= 2 options
    #   Final rows: pairwise no-orphan closure x_{i,close} + x_{j,close} <= 1
    rows: list[int] = []
    cols: list[int] = []
    vals: list[float] = []
    ub: list[float] = [budget_k]

    # Row 0: budget
    for v_idx in range(m):
        rows.append(0); cols.append(v_idx); vals.append(costs[v_idx])

    row_cursor = 1
    var_by_crossing: dict[int, list[int]] = {}
    close_var: dict[int, int] = {}
    for v_idx, (i, code, _, _) in enumerate(vars_list):
        var_by_crossing.setdefault(i, []).append(v_idx)
        if code == "closure":
            close_var[i] = v_idx

    for i, v_idxs in var_by_crossing.items():
        if len(v_idxs) > 1:
            for v_idx in v_idxs:
                rows.append(row_cursor); cols.append(v_idx); vals.append(1.0)
            ub.append(1.0)
            row_cursor += 1

    for i, j in (orphan_pairs or ()):
        if i in close_var and j in close_var:
            rows.append(row_cursor); cols.append(close_var[i]); vals.append(1.0)
            rows.append(row_cursor); cols.append(close_var[j]); vals.append(1.0)
            ub.append(1.0)
            row_cursor += 1

    A = csc_matrix((vals, (rows, cols)), shape=(row_cursor, m))
    constraints = LinearConstraint(A, lb=-np.inf, ub=np.array(ub, dtype=float))
    res = milp(
        c=c_obj,
        integrality=np.ones(m, dtype=int),
        bounds=Bounds(0.0, 1.0),
        constraints=constraints,
        options={"mip_rel_gap": 1e-4, "time_limit": 20.0},
    )
    if res.x is None:
        raise RuntimeError(f"HiGHS MILP failed: {res.message}")

    chosen: dict[int, str] = {}
    spent = 0.0
    total_ben = 0.0
    for v_idx, val in enumerate(res.x):
        if val > 0.5:
            i, code, cost, ben = vars_list[v_idx]
            chosen[i] = code
            spent += cost
            total_ben += ben
    return chosen, spent, total_ben


def solve_rank_gates_baseline(
    rank_score: np.ndarray,
    options: list[tuple[int, str, float, float]],
    budget_k: float,
) -> tuple[dict[int, str], float, float]:
    """Baseline policy: rank crossings by `rank_score` descending and install standard gates
    (gates_passive / gates_fls, or gates_4q if already gated) until budget runs out.
    """
    gate_opt: dict[int, tuple[str, float, float]] = {}
    for i, code, cost, ben in options:
        if code in ("gates_passive", "gates_fls", "gates_4q"):
            gate_opt[i] = (code, cost, ben)

    chosen: dict[int, str] = {}
    spent = 0.0
    total_ben = 0.0
    for i in np.argsort(-rank_score, kind="mergesort"):
        opt = gate_opt.get(int(i))
        if opt is None:
            continue
        code, cost, ben = opt
        if spent + cost <= budget_k + 1e-9:
            chosen[int(i)] = code
            spent += cost
            total_ben += ben
    return chosen, spent, total_ben


def usdot_style_hazard_score(trains: np.ndarray, aadt: np.ndarray, wd_codes: list[str],
                             y_train: np.ndarray) -> np.ndarray:
    """Section 130 / USDOT-style hazard index combining exposure, protection class, and crash history."""
    t = np.maximum(np.nan_to_num(trains, nan=0.0), 0.0)
    v = np.maximum(np.nan_to_num(aadt, nan=0.0), 0.0)
    # Approximate USDOT basic hazard factor: passive > FLS > gates, boosted by observed crash history
    pf = np.array([
        1.0 if w in PASSIVE_WD else (0.55 if w in FLS_WD else 0.25)
        for w in wd_codes
    ], dtype=float)
    basic = pf * np.power((t + 0.5) * (v + 10.0), 0.35)
    # Blend with observed 7-year history (USDOT APS step 2 style)
    return 0.5 * (basic / max(np.mean(basic), 1e-6)) + 0.5 * (y_train / max(np.mean(y_train), 1e-6))


def run_allocator(
    conn: psycopg.Connection,
    *,
    budgets_m: tuple[int, ...] = DEFAULT_BUDGETS_M,
    headline_budget_m: int = 100,
    mc_draws: int = 200,
    seed: int = 42,
) -> dict:
    """Run calibration check, exact MIP vs benchmarks across budgets, and Monte Carlo CMF stability.

    Persists aggregate summary into mart.model_run (variant='mckp_eb_v1') without storing a public
    crossing-by-crossing recommendation list.
    """
    run_row = conn.execute(
        "SELECT run_id, data_as_of, metrics FROM mart.model_run "
        "WHERE model_family = 'crossing_risk' AND variant = 'stage4_asof_structural' "
        "ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    if not run_row:
        raise NotReady("stage4_asof_structural run not found in mart.model_run")

    src_run_id, data_as_of, src_metrics = run_row
    theta = float(src_metrics["nb_theta"])

    rows = conn.execute(
        """
        SELECT
            sc.crossing_id, sc.state, sc.latitude, sc.longitude,
            sc.trains_per_day, sc.aadt, sc.y_train, sc.y_test,
            sc.pred_nb, sc.pred_xgb,
            sn.wd_code, sn.highway_near
        FROM mart.crossing_model_scores sc
        JOIN mart.crossing_snapshots sn
          ON sn.crossing_id = sc.crossing_id AND sn.as_of_date = '2021-12-31'
        WHERE sc.run_id = %s
        ORDER BY sc.crossing_id
        """,
        (src_run_id,),
    ).fetchall()
    if not rows:
        raise NotReady(f"no crossing_model_scores found for run_id={src_run_id}")

    n = len(rows)
    states = [r[1] or "Unknown" for r in rows]
    lat = np.array([float(r[2]) for r in rows])
    lon = np.array([float(r[3]) for r in rows])
    trains = np.array([np.nan if r[4] is None else float(r[4]) for r in rows])
    aadt = np.array([np.nan if r[5] is None else float(r[5]) for r in rows])
    y_train = np.array([int(r[6]) for r in rows], dtype=float)
    y_test = np.array([int(r[7]) for r in rows], dtype=float)
    pred_nb = np.array([float(r[8]) for r in rows])
    pred_xgb = np.array([float(r[9]) for r in rows])
    wd_codes = [r[10] or "Unknown" for r in rows]
    hwy_near = [r[11] for r in rows]

    # 1. Empirical Bayes shrinkage + calibration audit
    lam_eb = empirical_bayes_rate(pred_nb, y_train, theta=theta, train_years=7)
    calibration = {
        "nb": compute_calibration(pred_nb, y_test, test_years=4),
        "eb_nb": compute_calibration(lam_eb, y_test, test_years=4),
        "xgb": compute_calibration(pred_xgb, y_test, test_years=4),
        "nb_theta": round(theta, 4),
    }

    # 2. Nearest neighbor distances for closure eligibility + build eligible treatment options
    nn_miles, nn_idx = nearest_neighbor_miles(lat, lon)
    options, orphan_pairs = build_options(lam_eb, wd_codes, hwy_near, aadt, nn_miles, nn_idx, allow_closure=True)
    options_noc, _ = build_options(lam_eb, wd_codes, hwy_near, aadt, nn_miles, nn_idx, allow_closure=False)
    closure_elig_n = sum(1 for _, c, _, _ in options if c == "closure")
    log.info("allocator: %d crossings, %d options, %d closure-eligible, %d isolated pairs",
             n, len(options), closure_elig_n, len(orphan_pairs))

    # Pre-draw M paired CMF scenarios (Triangular centered at published point CMF) so every
    # fixed portfolio is evaluated under the EXACT SAME uncertainty draws (no optimizer's curse).
    rng = np.random.default_rng(seed)
    point_cmfs = {code: t.cmf for code, t in TREATMENTS.items()}
    cmf_draws: list[dict[str, float]] = [
        {
            code: (0.0 if t.cmf_lo == t.cmf_hi else float(rng.triangular(t.cmf_lo, t.cmf, t.cmf_hi)))
            for code, t in TREATMENTS.items()
        }
        for _ in range(mc_draws)
    ]
    pvf = pv_factor(DEFAULT_HORIZON_YEARS, DEFAULT_DISCOUNT_RATE)

    # 3. Budget frontier: Exact MIP (with & without closures) vs Greedy vs Section-130 vs Exposure Gates
    #    Each fixed portfolio is scored BOTH on:
    #      (a) 25-yr discounted modeled collisions prevented (with paired fixed-portfolio CMF p05-p95)
    #      (b) ACTUAL observed 2022-2025 collisions prevented (non-circular backtest!)
    exp_score = np.maximum(np.nan_to_num(trains, nan=0.0), 0.0) * np.maximum(np.nan_to_num(aadt, nan=0.0), 0.0)
    sec130_score = usdot_style_hazard_score(trains, aadt, wd_codes, y_train)

    frontier: list[dict] = []
    treatment_mix: list[dict] = []
    headline_chosen: dict[int, str] = {}
    headline_noc_chosen: dict[int, str] = {}
    headline_sec130_chosen: dict[int, str] = {}
    headline_exp_chosen: dict[int, str] = {}
    headline_cost = 0.0
    headline_ben = 0.0

    opt_lookup = {(i, c): (cost, ben) for i, c, cost, ben in options}

    for bm in budgets_m:
        bk = float(bm) * 1000.0  # $M -> $K
        mip_ch, mip_cost, mip_ben = solve_mckp_mip(options, bk, orphan_pairs)
        noc_ch, noc_cost, noc_ben = solve_mckp_mip(options_noc, bk, ())
        gr_ch, gr_cost, gr_ben = solve_mckp_greedy(options, bk, orphan_pairs)
        s130_ch, s130_cost, s130_ben = solve_rank_gates_baseline(sec130_score, options, bk)
        exp_ch, exp_cost, exp_ben = solve_rank_gates_baseline(exp_score, options, bk)

        # Fixed-portfolio paired CMF uncertainty (modeled 25-yr PV)
        mip_mc  = np.array([eval_portfolio(mip_ch,  lam_eb, d, pvf) for d in cmf_draws])
        noc_mc  = np.array([eval_portfolio(noc_ch,  lam_eb, d, pvf) for d in cmf_draws])
        s130_mc = np.array([eval_portfolio(s130_ch, lam_eb, d, pvf) for d in cmf_draws])
        exp_mc  = np.array([eval_portfolio(exp_ch,  lam_eb, d, pvf) for d in cmf_draws])

        # ACTUAL 2022-2025 held-out collision backtest (non-circular!)
        bt_mip  = eval_portfolio(mip_ch,  y_test, point_cmfs, 1.0)
        bt_noc  = eval_portfolio(noc_ch,  y_test, point_cmfs, 1.0)
        bt_s130 = eval_portfolio(s130_ch, y_test, point_cmfs, 1.0)
        bt_exp  = eval_portfolio(exp_ch,  y_test, point_cmfs, 1.0)

        bt_mip_mc  = np.array([eval_portfolio(mip_ch,  y_test, d, 1.0) for d in cmf_draws])
        bt_noc_mc  = np.array([eval_portfolio(noc_ch,  y_test, d, 1.0) for d in cmf_draws])
        bt_s130_mc = np.array([eval_portfolio(s130_ch, y_test, d, 1.0) for d in cmf_draws])
        bt_exp_mc  = np.array([eval_portfolio(exp_ch,  y_test, d, 1.0) for d in cmf_draws])

        gap_pct = 100.0 * (mip_ben - gr_ben) / max(mip_ben, 1e-9)
        frontier.append({
            "budget_m": bm,
            "mip_prevented": round(mip_ben, 2),
            "mip_p05": round(float(np.percentile(mip_mc, 5)), 1),
            "mip_p95": round(float(np.percentile(mip_mc, 95)), 1),
            "mip_crossings": len(mip_ch),
            "mip_spent_m": round(mip_cost / 1000.0, 2),
            "noc_prevented": round(noc_ben, 2),
            "noc_p05": round(float(np.percentile(noc_mc, 5)), 1),
            "noc_p95": round(float(np.percentile(noc_mc, 95)), 1),
            "noc_crossings": len(noc_ch),
            "greedy_prevented": round(gr_ben, 2),
            "mip_vs_greedy_gap_pct": round(gap_pct, 4),
            "section130_prevented": round(s130_ben, 2),
            "section130_p05": round(float(np.percentile(s130_mc, 5)), 1),
            "section130_p95": round(float(np.percentile(s130_mc, 95)), 1),
            "section130_crossings": len(s130_ch),
            "exposure_gates_prevented": round(exp_ben, 2),
            "exposure_p05": round(float(np.percentile(exp_mc, 5)), 1),
            "exposure_p95": round(float(np.percentile(exp_mc, 95)), 1),
            "exposure_gates_crossings": len(exp_ch),
            "mip_gain_vs_sec130_pct": round(100.0 * (mip_ben / max(s130_ben, 1e-9) - 1.0), 1),
            "noc_gain_vs_sec130_pct": round(100.0 * (noc_ben / max(s130_ben, 1e-9) - 1.0), 1),
            # Actual 2022-2025 held-out backtest metrics
            "bt_mip": round(bt_mip, 2),
            "bt_mip_p05": round(float(np.percentile(bt_mip_mc, 5)), 1),
            "bt_mip_p95": round(float(np.percentile(bt_mip_mc, 95)), 1),
            "bt_noc": round(bt_noc, 2),
            "bt_noc_p05": round(float(np.percentile(bt_noc_mc, 5)), 1),
            "bt_noc_p95": round(float(np.percentile(bt_noc_mc, 95)), 1),
            "bt_sec130": round(bt_s130, 2),
            "bt_sec130_p05": round(float(np.percentile(bt_s130_mc, 5)), 1),
            "bt_sec130_p95": round(float(np.percentile(bt_s130_mc, 95)), 1),
            "bt_exp": round(bt_exp, 2),
            "bt_exp_p05": round(float(np.percentile(bt_exp_mc, 5)), 1),
            "bt_exp_p95": round(float(np.percentile(bt_exp_mc, 95)), 1),
            "bt_mip_gain_vs_sec130_pct": round(100.0 * (bt_mip / max(bt_s130, 1e-9) - 1.0), 1),
            "bt_noc_gain_vs_sec130_pct": round(100.0 * (bt_noc / max(bt_s130, 1e-9) - 1.0), 1),
        })

        # Treatment mix at each budget (full MIP)
        counts_t: dict[str, int] = {}
        spend_t: dict[str, float] = {}
        ben_t: dict[str, float] = {}
        bt_t: dict[str, float] = {}
        for i, code in mip_ch.items():
            cost, ben = opt_lookup[(i, code)]
            counts_t[code] = counts_t.get(code, 0) + 1
            spend_t[code] = spend_t.get(code, 0.0) + cost
            ben_t[code] = ben_t.get(code, 0.0) + ben
            bt_t[code] = bt_t.get(code, 0.0) + y_test[i] * (1.0 - point_cmfs[code])
        for code in TREATMENTS:
            if counts_t.get(code, 0) > 0:
                treatment_mix.append({
                    "budget_m": bm, "treatment": code, "label": TREATMENTS[code].label,
                    "crossings": counts_t[code],
                    "spend_m": round(spend_t[code] / 1000.0, 2),
                    "prevented": round(ben_t[code], 2),
                    "bt_prevented": round(bt_t[code], 2),
                })

        if bm == headline_budget_m:
            headline_chosen, headline_cost, headline_ben = mip_ch, mip_cost, mip_ben
            headline_noc_chosen = noc_ch
            headline_sec130_chosen = s130_ch
            headline_exp_chosen = exp_ch

    # 4. Aggregate rollups at headline budget (by state and existing warning device — no crossing IDs)
    by_state: dict[str, dict] = {}
    by_device: dict[str, dict] = {}
    for i, code in headline_chosen.items():
        cost, ben = opt_lookup[(i, code)]
        st = states[i]
        s_rec = by_state.setdefault(st, {"state": st, "crossings": 0, "spend_m": 0.0, "prevented": 0.0})
        s_rec["crossings"] += 1; s_rec["spend_m"] += cost / 1000.0; s_rec["prevented"] += ben
        wd = wd_codes[i]
        d_rec = by_device.setdefault(wd, {"existing_device": wd, "crossings": 0, "spend_m": 0.0, "prevented": 0.0})
        d_rec["crossings"] += 1; d_rec["spend_m"] += cost / 1000.0; d_rec["prevented"] += ben

    state_summary = sorted(
        [{**v, "spend_m": round(v["spend_m"], 2), "prevented": round(v["prevented"], 2)} for v in by_state.values()],
        key=lambda x: -x["prevented"],
    )[:15]
    device_summary = sorted(
        [{**v, "spend_m": round(v["spend_m"], 2), "prevented": round(v["prevented"], 2)} for v in by_device.values()],
        key=lambda x: -x["prevented"],
    )

    # 5. Discount-rate sensitivity at headline budget (3% vs 7% per OMB Circular A-94)
    opts_7, _ = build_options(lam_eb, wd_codes, hwy_near, aadt, nn_miles, nn_idx, rate=0.07)
    mip7_ch, mip7_cost, mip7_ben = solve_mckp_mip(opts_7, float(headline_budget_m) * 1000.0, orphan_pairs)
    overlap_3_7 = len(set(headline_chosen) & set(mip7_ch)) / max(len(headline_chosen), 1)
    discount_sensitivity = {
        "rate_3pct_prevented_pv": round(headline_ben, 2),
        "rate_3pct_crossings": len(headline_chosen),
        "rate_7pct_prevented_pv": round(mip7_ben, 2),
        "rate_7pct_crossings": len(mip7_ch),
        "crossing_overlap_pct": round(100.0 * overlap_3_7, 1),
    }

    # 6. Paired Monte Carlo uncertainty (FIXED portfolios under identical 200 CMF draws — no
    #    optimizer's curse!) + separate re-optimization strictly for selection stability!
    fixed_mip_pv  = np.array([eval_portfolio(headline_chosen,        lam_eb, d, pvf) for d in cmf_draws])
    fixed_noc_pv  = np.array([eval_portfolio(headline_noc_chosen,    lam_eb, d, pvf) for d in cmf_draws])
    fixed_s130_pv = np.array([eval_portfolio(headline_sec130_chosen, lam_eb, d, pvf) for d in cmf_draws])
    diff_mip_s130_pv = fixed_mip_pv - fixed_s130_pv
    diff_noc_s130_pv = fixed_noc_pv - fixed_s130_pv

    fixed_mip_bt  = np.array([eval_portfolio(headline_chosen,        y_test, d, 1.0) for d in cmf_draws])
    fixed_noc_bt  = np.array([eval_portfolio(headline_noc_chosen,    y_test, d, 1.0) for d in cmf_draws])
    fixed_s130_bt = np.array([eval_portfolio(headline_sec130_chosen, y_test, d, 1.0) for d in cmf_draws])
    diff_mip_s130_bt = fixed_mip_bt - fixed_s130_bt
    diff_noc_s130_bt = fixed_noc_bt - fixed_s130_bt
    pct_mip_s130_bt  = 100.0 * (fixed_mip_bt / np.maximum(fixed_s130_bt, 1e-9) - 1.0)
    pct_noc_s130_bt  = 100.0 * (fixed_noc_bt / np.maximum(fixed_s130_bt, 1e-9) - 1.0)

    # Paired crossing bootstrap on the 2022-2025 actual-collisions backtest (B = 500)
    bt_vec_mip  = np.array([y_test[i] * (1.0 - point_cmfs[headline_chosen[i]]) if i in headline_chosen else 0.0 for i in range(n)])
    bt_vec_noc  = np.array([y_test[i] * (1.0 - point_cmfs[headline_noc_chosen[i]]) if i in headline_noc_chosen else 0.0 for i in range(n)])
    bt_vec_s130 = np.array([y_test[i] * (1.0 - point_cmfs[headline_sec130_chosen[i]]) if i in headline_sec130_chosen else 0.0 for i in range(n)])
    bt_boot_diff_mip = []
    bt_boot_diff_noc = []
    for _ in range(500):
        w_b = rng.multinomial(n, np.full(n, 1.0 / n))
        bt_boot_diff_mip.append(float(np.dot(w_b, bt_vec_mip - bt_vec_s130)))
        bt_boot_diff_noc.append(float(np.dot(w_b, bt_vec_noc - bt_vec_s130)))

    # Re-optimize across the same 200 CMF draws strictly to measure selection stability
    bk_head = float(headline_budget_m) * 1000.0
    sel_freq: dict[int, int] = {}
    same_treat_freq: dict[tuple[int, str], int] = {}
    for cmf_draw in cmf_draws:
        mc_opts, _ = build_options(lam_eb, wd_codes, hwy_near, aadt, nn_miles, nn_idx, cmf_override=cmf_draw)
        mc_ch, _, _ = solve_mckp_greedy(mc_opts, bk_head, orphan_pairs)
        for i, code in mc_ch.items():
            sel_freq[i] = sel_freq.get(i, 0) + 1
            same_treat_freq[(i, code)] = same_treat_freq.get((i, code), 0) + 1

    stable_90 = [i for i in headline_chosen if sel_freq.get(i, 0) >= 0.90 * mc_draws]
    stable_50 = [i for i in headline_chosen if sel_freq.get(i, 0) >= 0.50 * mc_draws]
    exact_90 = [i for i, c in headline_chosen.items() if same_treat_freq.get((i, c), 0) >= 0.90 * mc_draws]
    spend_stable_90 = sum(opt_lookup[(i, headline_chosen[i])][0] for i in stable_90) / max(headline_cost, 1.0)

    stability = {
        "budget_m": headline_budget_m,
        "mc_draws": mc_draws,
        # Fixed-portfolio evaluated under uncertainty (no optimizer's curse)
        "fixed_pv_point": round(headline_ben, 1),
        "fixed_pv_p05": round(float(np.percentile(fixed_mip_pv, 5)), 1),
        "fixed_pv_p50": round(float(np.percentile(fixed_mip_pv, 50)), 1),
        "fixed_pv_p95": round(float(np.percentile(fixed_mip_pv, 95)), 1),
        "paired_pv_gain_p05": round(float(np.percentile(diff_mip_s130_pv, 5)), 1),
        "paired_pv_gain_p50": round(float(np.percentile(diff_mip_s130_pv, 50)), 1),
        "paired_pv_gain_p95": round(float(np.percentile(diff_mip_s130_pv, 95)), 1),
        "paired_noc_pv_gain_p05": round(float(np.percentile(diff_noc_s130_pv, 5)), 1),
        "paired_noc_pv_gain_p50": round(float(np.percentile(diff_noc_s130_pv, 50)), 1),
        "paired_noc_pv_gain_p95": round(float(np.percentile(diff_noc_s130_pv, 95)), 1),
        # Actual 2022-2025 held-out backtest at headline budget (paired CMF + paired crossing bootstrap)
        "bt_mip_point": round(float(np.sum(bt_vec_mip)), 1),
        "bt_noc_point": round(float(np.sum(bt_vec_noc)), 1),
        "bt_sec130_point": round(float(np.sum(bt_vec_s130)), 1),
        "bt_exp_point": round(eval_portfolio(headline_exp_chosen, y_test, point_cmfs, 1.0), 1),
        "bt_gain_cmf_p05": round(float(np.percentile(diff_mip_s130_bt, 5)), 1),
        "bt_gain_cmf_p50": round(float(np.percentile(diff_mip_s130_bt, 50)), 1),
        "bt_gain_cmf_p95": round(float(np.percentile(diff_mip_s130_bt, 95)), 1),
        "bt_gain_pct_p05": round(float(np.percentile(pct_mip_s130_bt, 5)), 1),
        "bt_gain_pct_p50": round(float(np.percentile(pct_mip_s130_bt, 50)), 1),
        "bt_gain_pct_p95": round(float(np.percentile(pct_mip_s130_bt, 95)), 1),
        "bt_noc_gain_pct_p05": round(float(np.percentile(pct_noc_s130_bt, 5)), 1),
        "bt_noc_gain_pct_p50": round(float(np.percentile(pct_noc_s130_bt, 50)), 1),
        "bt_noc_gain_pct_p95": round(float(np.percentile(pct_noc_s130_bt, 95)), 1),
        "bt_boot_diff_mip_lo": round(float(np.percentile(bt_boot_diff_mip, 2.5)), 1),
        "bt_boot_diff_mip_hi": round(float(np.percentile(bt_boot_diff_mip, 97.5)), 1),
        "bt_boot_diff_noc_lo": round(float(np.percentile(bt_boot_diff_noc, 2.5)), 1),
        "bt_boot_diff_noc_hi": round(float(np.percentile(bt_boot_diff_noc, 97.5)), 1),
        # Selection stability under re-optimization
        "headline_crossings": len(headline_chosen),
        "selected_ge90pct": len(stable_90),
        "selected_ge90pct_share": round(100.0 * len(stable_90) / max(len(headline_chosen), 1), 1),
        "exact_treatment_ge90pct": len(exact_90),
        "selected_ge50pct": len(stable_50),
        "budget_share_ge90pct": round(100.0 * spend_stable_90, 1),
    }

    summary = {
        "source_crossing_run_id": int(src_run_id),
        "data_as_of": str(data_as_of),
        "n_crossings": n,
        "n_options": len(options),
        "closure_eligible_crossings": closure_elig_n,
        "orphan_closure_pairs": len(orphan_pairs),
        "horizon_years": DEFAULT_HORIZON_YEARS,
        "discount_rate": DEFAULT_DISCOUNT_RATE,
        "pv_factor": round(pv_factor(DEFAULT_HORIZON_YEARS, DEFAULT_DISCOUNT_RATE), 3),
        "treatments": [
            {
                "code": t.code, "label": t.label, "cmf": t.cmf,
                "cmf_range": f"{t.cmf_lo:.2f}-{t.cmf_hi:.2f}",
                "reduction_pct": round(100.0 * (1.0 - t.cmf)),
                "capex_k": t.capex_k, "om_k_yr": t.om_k_yr,
                "lifecycle_cost_k": round(t.lifecycle_cost_k(), 1),
                "source": t.source,
            }
            for t in TREATMENTS.values()
        ],
        "calibration": calibration,
        "frontier": frontier,
        "treatment_mix": treatment_mix,
        "state_summary": state_summary,
        "device_summary": device_summary,
        "discount_sensitivity": discount_sensitivity,
        "stability": stability,
    }

    params = {
        "source_crossing_run_id": int(src_run_id),
        "horizon_years": DEFAULT_HORIZON_YEARS,
        "discount_rate": DEFAULT_DISCOUNT_RATE,
        "budgets_m": list(budgets_m),
        "headline_budget_m": headline_budget_m,
        "mc_draws": mc_draws,
        "closure_max_aadt": 500,
        "closure_max_mi": 0.5,
        "solver": "scipy.optimize.milp (HiGHS)",
    }

    with conn.transaction():
        conn.execute("DELETE FROM mart.model_run WHERE model_family = 'crossing_allocator'")
        rid = conn.execute(
            """
            INSERT INTO mart.model_run
              (model_family, variant, data_as_of, train_start, train_end, test_start, test_end, params, metrics)
            VALUES ('crossing_allocator', 'mckp_eb_v1', %s::date, 2015, 2021, 2022, 2025, %s::jsonb, %s::jsonb)
            RETURNING run_id
            """,
            (data_as_of, json.dumps(params), json.dumps(summary)),
        ).fetchone()[0]
    conn.commit()
    summary["run_id"] = int(rid)
    return summary
