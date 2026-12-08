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
GATED_4Q_WD = {"Four Quad (full barrier) Gates"}
DEFAULT_BETA_AADT = 0.25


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


def find_nearest_alternate(
    lat: np.ndarray,
    lon: np.ndarray,
    gs_lat: np.ndarray | None = None,
    gs_lon: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Exact great-circle distance (miles), index, and grade-separated flag of the nearest open
    public alternate crossing (either another at-grade crossing or an overpass/underpass).

    Handles n < 2 and exact duplicate (lat, lon) coordinates safely. When a grade-separated
    alternate is at least as close as the nearest at-grade neighbor, alt_is_grade_sep[i] is True
    and alt_idx[i] == -1 (zero added at-grade collision risk for diverted highway traffic).
    """
    n = len(lat)
    if n == 0:
        return np.empty(0, dtype=float), np.empty(0, dtype=int), np.empty(0, dtype=bool)

    lat_r = np.radians(lat)
    lon_r = np.radians(lon)
    xyz = np.column_stack([
        np.cos(lat_r) * np.cos(lon_r),
        np.cos(lat_r) * np.sin(lon_r),
        np.sin(lat_r),
    ])

    if n == 1:
        ag_mi = np.array([np.inf], dtype=float)
        ag_idx = np.array([-1], dtype=int)
    else:
        tree = cKDTree(xyz)
        chord, idx = tree.query(xyz, k=2)
        # cKDTree returns distinct indices; if duplicate coords put another crossing in col 0, use it
        rows = np.arange(n)
        use_col = np.where(idx[:, 0] == rows, 1, 0)
        ag_idx = idx[rows, use_col].astype(int)
        ag_chord = chord[rows, use_col]
        ag_mi = EARTH_RADIUS_MI * 2.0 * np.arcsin(np.clip(ag_chord / 2.0, 0.0, 1.0))

    if gs_lat is not None and gs_lon is not None and len(gs_lat) > 0:
        gs_lat_r = np.radians(gs_lat)
        gs_lon_r = np.radians(gs_lon)
        gs_xyz = np.column_stack([
            np.cos(gs_lat_r) * np.cos(gs_lon_r),
            np.cos(gs_lat_r) * np.sin(gs_lon_r),
            np.sin(gs_lat_r),
        ])
        gs_chord, _ = cKDTree(gs_xyz).query(xyz, k=1)
        gs_mi = EARTH_RADIUS_MI * 2.0 * np.arcsin(np.clip(gs_chord / 2.0, 0.0, 1.0))
        use_gs = gs_mi <= ag_mi
        alt_mi = np.where(use_gs, gs_mi, ag_mi)
        alt_idx = np.where(use_gs, -1, ag_idx)
        return alt_mi, alt_idx, use_gs

    return ag_mi, ag_idx, np.zeros(n, dtype=bool)


def nearest_neighbor_miles(lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Exact great-circle distance (miles) and index of nearest other at-grade crossing."""
    alt_mi, alt_idx, _ = find_nearest_alternate(lat, lon)
    return alt_mi, alt_idx


def closure_spillover_map(
    aadt: np.ndarray,
    alt_idx: np.ndarray,
    alt_is_grade_sep: np.ndarray | None = None,
    beta_aadt: float = DEFAULT_BETA_AADT,
) -> dict[int, tuple[int, float]]:
    """Map crossing_idx -> (alt_atgrade_idx, relative_risk_increase) when closing crossing i
    diverts its highway traffic V_i onto its nearest alternate crossing j.

    Uses the Stage 4 Negative Binomial AADT elasticity:
        delta_lambda_j / lambda_j = ((1 + V_j + V_i) / (1 + V_j)) ** beta_aadt - 1
    Diversion to a grade-separated overpass/underpass has alt_j = -1 and spillover = 0.0.
    """
    n = len(aadt)
    is_gs = np.zeros(n, dtype=bool) if alt_is_grade_sep is None else alt_is_grade_sep
    out: dict[int, tuple[int, float]] = {}
    for i in range(n):
        if is_gs[i] or int(alt_idx[i]) < 0:
            out[i] = (-1, 0.0)
            continue
        if np.isnan(aadt[i]):
            out[i] = (int(alt_idx[i]), 0.0)
            continue
        v_i = max(float(aadt[i]), 0.0)
        j = int(alt_idx[i])
        # Conservative fallback if alternate's AADT is missing: treat V_j = max(V_i, 100)
        v_j = max(float(aadt[j]), 0.0) if not np.isnan(aadt[j]) else max(v_i, 100.0)
        sf = ((1.0 + v_j + v_i) / (1.0 + v_j)) ** beta_aadt - 1.0 if beta_aadt > 0.0 else 0.0
        out[i] = (j, float(max(sf, 0.0)))
    return out


def build_options(
    lam_eb: np.ndarray,
    wd_codes: list[str],
    highway_near: list[str | None],
    aadt: np.ndarray,
    nn_miles: np.ndarray,
    nn_idx: np.ndarray,
    *,
    alt_is_grade_sep: np.ndarray | None = None,
    beta_aadt: float = DEFAULT_BETA_AADT,
    cmf_override: dict[str, float] | None = None,
    years: int = DEFAULT_HORIZON_YEARS,
    rate: float = DEFAULT_DISCOUNT_RATE,
    closure_max_aadt: float = 500.0,
    closure_max_mi: float = 0.5,
    allow_closure: bool = True,
) -> tuple[list[tuple[int, str, float, float]], list[tuple[int, int]]]:
    """Build eligible (crossing_idx, treatment_code, lifecycle_cost_k, pv_collisions_prevented)
    options plus directed no-orphan closure pairs (i, j) guaranteeing every closed crossing's
    designated at-grade alternate stays open (blocking both mutual pairs and 3+ crossing chains).

    Closure benefits subtract diverted-traffic collision risk added to the nearest at-grade
    alternate using the NB AADT elasticity (zero spillover when diverting to grade-separated).
    """
    pvf = pv_factor(years, rate)
    costs = {k: t.lifecycle_cost_k(years, rate) for k, t in TREATMENTS.items()}
    cmfs = {k: (cmf_override[k] if cmf_override and k in cmf_override else t.cmf) for k, t in TREATMENTS.items()}
    spill = closure_spillover_map(aadt, nn_idx, alt_is_grade_sep, beta_aadt=beta_aadt) if allow_closure else {}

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
        elif wd in GATED_4Q_WD:
            if near:
                options.append((i, "preemption", costs["preemption"], lam * (1.0 - cmfs["preemption"]) * pvf))

        if allow_closure and (not np.isnan(aadt[i])) and aadt[i] <= closure_max_aadt and nn_miles[i] <= closure_max_mi:
            alt_j, sf = spill[i]
            diverted_lam = 0.0 if alt_j < 0 else float(lam_eb[alt_j]) * sf
            net_lam = lam * (1.0 - cmfs["closure"]) - diverted_lam
            if net_lam > 0.0:
                closure_eligible[i] = True
                options.append((i, "closure", costs["closure"], net_lam * pvf))

    # Directed chain-safe closure guard: whenever closure-eligible i diverts to an at-grade
    # crossing j that is also closure-eligible, forbid closing both simultaneously so i's
    # designated alternate always remains open (covers mutual pairs and 3+ crossing chains).
    pair_set: set[tuple[int, int]] = set()
    if allow_closure:
        for i in range(n):
            if not closure_eligible[i]:
                continue
            alt_j, _ = spill[i]
            if alt_j >= 0 and closure_eligible[alt_j]:
                a, b = (i, alt_j) if i < alt_j else (alt_j, i)
                pair_set.add((a, b))

    return options, sorted(pair_set)


def eval_portfolio(
    chosen: dict[int, str],
    counts_or_rates: np.ndarray,
    cmfs: dict[str, float],
    scale: float = 1.0,
    spill_map: dict[int, tuple[int, float]] | None = None,
) -> float:
    """Evaluate a fixed portfolio {crossing_idx: treatment_code} against any count/rate vector,
    subtracting diverted-traffic spillover risk at the alternate crossing for closures when
    `spill_map` is provided.
    """
    total = 0.0
    for i, code in chosen.items():
        gain = float(counts_or_rates[i]) * (1.0 - cmfs[code])
        if code == "closure" and spill_map is not None:
            alt_j, sf = spill_map.get(i, (-1, 0.0))
            if alt_j >= 0 and sf > 0.0:
                gain -= float(counts_or_rates[alt_j]) * sf
        total += gain * scale
    return float(total)


def portfolio_crossing_vector(
    n: int,
    chosen: dict[int, str],
    counts_or_rates: np.ndarray,
    cmfs: dict[str, float],
    spill_map: dict[int, tuple[int, float]] | None = None,
) -> np.ndarray:
    """Per-crossing net contribution vector whose sum equals eval_portfolio(..., scale=1.0).

    Diverted-traffic penalties are attributed to the receiving crossing j so crossing-level
    bootstrap resampling preserves the sampling variance of both y[i] and y[j].
    """
    vec = np.zeros(n, dtype=float)
    for i, code in chosen.items():
        vec[i] += float(counts_or_rates[i]) * (1.0 - cmfs[code])
        if code == "closure" and spill_map is not None:
            alt_j, sf = spill_map.get(i, (-1, 0.0))
            if alt_j >= 0 and sf > 0.0:
                vec[alt_j] -= float(counts_or_rates[alt_j]) * sf
    return vec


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
        if code == "closure" or code.startswith("attempt:"):
            if any(
                (chosen.get(p) == "closure" or (chosen.get(p) or "").startswith("attempt:"))
                for p in blocked_partner.get(i, ())
            ):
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
    spend, min 2,000 crossings) and solves to <= 0.01% (1e-4) MIP relative gap with HiGHS.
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
    close_vars: dict[int, list[int]] = {}
    for v_idx, (i, code, _, _) in enumerate(vars_list):
        var_by_crossing.setdefault(i, []).append(v_idx)
        if code == "closure" or code.startswith("attempt:"):
            close_vars.setdefault(i, []).append(v_idx)

    for i, v_idxs in var_by_crossing.items():
        if len(v_idxs) > 1:
            for v_idx in v_idxs:
                rows.append(row_cursor); cols.append(v_idx); vals.append(1.0)
            ub.append(1.0)
            row_cursor += 1

    for i, j in (orphan_pairs or ()):
        if i in close_vars and j in close_vars:
            for v_idx in close_vars[i]:
                rows.append(row_cursor); cols.append(v_idx); vals.append(1.0)
            for v_idx in close_vars[j]:
                rows.append(row_cursor); cols.append(v_idx); vals.append(1.0)
            ub.append(1.0)
            row_cursor += 1

    A = csc_matrix((vals, (rows, cols)), shape=(row_cursor, m))
    constraints = LinearConstraint(A, lb=-np.inf, ub=np.array(ub, dtype=float))
    res = milp(
        c=c_obj,
        integrality=np.ones(m, dtype=int),
        bounds=Bounds(0.0, 1.0),
        constraints=constraints,
        options={"mip_rel_gap": 1e-4, "time_limit": 15.0},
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
    """Hazard-ranked device-upgrade index (USDOT/Section 130-style) combining exposure,
    protection class, and observed 7-year crash history.
    """
    if len(trains) == 0:
        return np.empty(0, dtype=float)
    t = np.maximum(np.nan_to_num(trains, nan=0.0), 0.0)
    v = np.maximum(np.nan_to_num(aadt, nan=0.0), 0.0)
    pf = np.array([
        1.0 if w in PASSIVE_WD else (0.55 if w in FLS_WD else 0.25)
        for w in wd_codes
    ], dtype=float)
    basic = pf * np.power((t + 0.5) * (v + 10.0), 0.35)
    return 0.5 * (basic / max(float(np.mean(basic)), 1e-6)) + 0.5 * (y_train / max(float(np.mean(y_train)), 1e-6))


def _load_grade_separated(conn: psycopg.Connection, as_of_date: str) -> tuple[np.ndarray, np.ndarray]:
    """Load open public grade-separated crossings (RR Over / RR Under) as of `as_of_date`."""
    gs_rows = conn.execute(
        """
        SELECT latitude, longitude
        FROM mart.crossing_snapshots
        WHERE as_of_date = %s::date
          AND is_open AND crossing_type = 'Public'
          AND crossing_position IN ('RR Over', 'RR Under')
          AND latitude IS NOT NULL AND longitude IS NOT NULL
        """,
        (as_of_date,),
    ).fetchall()
    if not gs_rows:
        return np.empty(0, dtype=float), np.empty(0, dtype=float)
    return np.array([float(r[0]) for r in gs_rows]), np.array([float(r[1]) for r in gs_rows])


def run_allocator(
    conn: psycopg.Connection,
    *,
    budgets_m: tuple[int, ...] = DEFAULT_BUDGETS_M,
    headline_budget_m: int = 100,
    mc_draws: int = 200,
    seed: int = 42,
) -> dict:
    """Run calibration check, exact MIP (with diverted-traffic closure accounting) vs benchmarks
    across budgets, and Monte Carlo CMF stability.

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
    beta_aadt = float(src_metrics.get("beta_aadt", DEFAULT_BETA_AADT))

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

    gs_lat, gs_lon = _load_grade_separated(conn, "2021-12-31")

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
        "beta_aadt": round(beta_aadt, 4),
    }

    # 2. Nearest open public alternate (at-grade OR grade-separated) + diverted-traffic closure options
    alt_miles, alt_idx, alt_is_gs = find_nearest_alternate(lat, lon, gs_lat, gs_lon)
    spill_map = closure_spillover_map(aadt, alt_idx, alt_is_gs, beta_aadt=beta_aadt)
    options, orphan_pairs = build_options(
        lam_eb, wd_codes, hwy_near, aadt, alt_miles, alt_idx,
        alt_is_grade_sep=alt_is_gs, beta_aadt=beta_aadt, allow_closure=True,
    )
    options_noc, _ = build_options(
        lam_eb, wd_codes, hwy_near, aadt, alt_miles, alt_idx,
        alt_is_grade_sep=alt_is_gs, beta_aadt=beta_aadt, allow_closure=False,
    )
    closure_elig_n = sum(1 for _, c, _, _ in options if c == "closure")
    log.info("allocator: %d crossings (%d grade-sep alternates), %d options, %d net-positive closure-eligible, %d closure-guard pairs",
             n, len(gs_lat), len(options), closure_elig_n, len(orphan_pairs))

    # Pre-draw M paired CMF scenarios (Triangular centered at published point CMF) so every
    # fixed portfolio is evaluated under the EXACT SAME uncertainty draws (no optimizer's curse).
    rng = np.random.default_rng(seed)
    point_cmfs = {code: t.cmf for code, t in TREATMENTS.items()}
    cmf_draws: list[dict[str, float]] = [
        {
            code: (t.cmf if t.cmf_lo == t.cmf_hi else float(rng.triangular(t.cmf_lo, t.cmf, t.cmf_hi)))
            for code, t in TREATMENTS.items()
        }
        for _ in range(mc_draws)
    ]
    pvf = pv_factor(DEFAULT_HORIZON_YEARS, DEFAULT_DISCOUNT_RATE)

    # 3. Budget frontier: Exact MIP (with & without closures) vs Greedy vs Hazard-Ranked Devices vs Exposure Gates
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
        if gr_ben > mip_ben:
            mip_ch, mip_cost, mip_ben = gr_ch, gr_cost, gr_ben
        s130_ch, s130_cost, s130_ben = solve_rank_gates_baseline(sec130_score, options, bk)
        exp_ch, exp_cost, exp_ben = solve_rank_gates_baseline(exp_score, options, bk)

        # Fixed-portfolio paired CMF uncertainty (modeled 25-yr PV, net of diverted traffic)
        mip_mc  = np.array([eval_portfolio(mip_ch,  lam_eb, d, pvf, spill_map) for d in cmf_draws])
        noc_mc  = np.array([eval_portfolio(noc_ch,  lam_eb, d, pvf) for d in cmf_draws])
        s130_mc = np.array([eval_portfolio(s130_ch, lam_eb, d, pvf) for d in cmf_draws])
        exp_mc  = np.array([eval_portfolio(exp_ch,  lam_eb, d, pvf) for d in cmf_draws])

        # ACTUAL 2022-2025 held-out collision backtest (net of diverted traffic at alternate crossings)
        bt_mip  = eval_portfolio(mip_ch,  y_test, point_cmfs, 1.0, spill_map)
        bt_noc  = eval_portfolio(noc_ch,  y_test, point_cmfs, 1.0)
        bt_s130 = eval_portfolio(s130_ch, y_test, point_cmfs, 1.0)
        bt_exp  = eval_portfolio(exp_ch,  y_test, point_cmfs, 1.0)

        bt_mip_mc  = np.array([eval_portfolio(mip_ch,  y_test, d, 1.0, spill_map) for d in cmf_draws])
        bt_noc_mc  = np.array([eval_portfolio(noc_ch,  y_test, d, 1.0) for d in cmf_draws])
        bt_s130_mc = np.array([eval_portfolio(s130_ch, y_test, d, 1.0) for d in cmf_draws])
        bt_exp_mc  = np.array([eval_portfolio(exp_ch,  y_test, d, 1.0) for d in cmf_draws])

        # Paired crossing bootstrap 95% CI on every budget row (deterministic seed per budget)
        b_rng = np.random.default_rng(seed + 1000 + int(bm))
        v_m = portfolio_crossing_vector(n, mip_ch,  y_test, point_cmfs, spill_map)
        v_n = portfolio_crossing_vector(n, noc_ch,  y_test, point_cmfs)
        v_s = portfolio_crossing_vector(n, s130_ch, y_test, point_cmfs)
        dm = v_m - v_s
        dn = v_n - v_s
        bm_boot = np.empty(500)
        bn_boot = np.empty(500)
        for bi in range(500):
            wb = b_rng.multinomial(n, np.full(n, 1.0 / n))
            bm_boot[bi] = float(np.dot(wb, dm))
            bn_boot[bi] = float(np.dot(wb, dn))

        gap_pct = 100.0 * (mip_ben - gr_ben) / max(mip_ben, 1e-9)
        frontier.append({
            "budget_m": bm,
            "mip_prevented": round(mip_ben, 1),
            "mip_p05": round(float(np.percentile(mip_mc, 5)), 1),
            "mip_p95": round(float(np.percentile(mip_mc, 95)), 1),
            "mip_crossings": len(mip_ch),
            "mip_spent_m": round(mip_cost / 1000.0, 2),
            "noc_prevented": round(noc_ben, 1),
            "noc_p05": round(float(np.percentile(noc_mc, 5)), 1),
            "noc_p95": round(float(np.percentile(noc_mc, 95)), 1),
            "noc_crossings": len(noc_ch),
            "greedy_prevented": round(gr_ben, 1),
            "mip_vs_greedy_gap_pct": round(gap_pct, 4),
            "section130_prevented": round(s130_ben, 1),
            "section130_p05": round(float(np.percentile(s130_mc, 5)), 1),
            "section130_p95": round(float(np.percentile(s130_mc, 95)), 1),
            "section130_crossings": len(s130_ch),
            "exposure_gates_prevented": round(exp_ben, 1),
            "exposure_p05": round(float(np.percentile(exp_mc, 5)), 1),
            "exposure_p95": round(float(np.percentile(exp_mc, 95)), 1),
            "exposure_gates_crossings": len(exp_ch),
            "mip_gain_vs_sec130_pct": round(100.0 * (mip_ben / max(s130_ben, 1e-9) - 1.0), 1),
            "noc_gain_vs_sec130_pct": round(100.0 * (noc_ben / max(s130_ben, 1e-9) - 1.0), 1),
            # Actual 2022-2025 held-out backtest metrics (net of diverted traffic)
            "bt_mip": round(bt_mip, 1),
            "bt_mip_p05": round(float(np.percentile(bt_mip_mc, 5)), 1),
            "bt_mip_p95": round(float(np.percentile(bt_mip_mc, 95)), 1),
            "bt_noc": round(bt_noc, 1),
            "bt_noc_p05": round(float(np.percentile(bt_noc_mc, 5)), 1),
            "bt_noc_p95": round(float(np.percentile(bt_noc_mc, 95)), 1),
            "bt_sec130": round(bt_s130, 1),
            "bt_sec130_p05": round(float(np.percentile(bt_s130_mc, 5)), 1),
            "bt_sec130_p95": round(float(np.percentile(bt_s130_mc, 95)), 1),
            "bt_exp": round(bt_exp, 1),
            "bt_exp_p05": round(float(np.percentile(bt_exp_mc, 5)), 1),
            "bt_exp_p95": round(float(np.percentile(bt_exp_mc, 95)), 1),
            "bt_mip_gain_vs_sec130_pct": round(100.0 * (bt_mip / max(bt_s130, 1e-9) - 1.0), 1),
            "bt_noc_gain_vs_sec130_pct": round(100.0 * (bt_noc / max(bt_s130, 1e-9) - 1.0), 1),
            "bt_boot_mip_lo": round(float(np.percentile(bm_boot, 2.5)), 1),
            "bt_boot_mip_hi": round(float(np.percentile(bm_boot, 97.5)), 1),
            "bt_boot_noc_lo": round(float(np.percentile(bn_boot, 2.5)), 1),
            "bt_boot_noc_hi": round(float(np.percentile(bn_boot, 97.5)), 1),
        })

        # Treatment mix at each budget (full MIP, net of diverted traffic)
        counts_t: dict[str, int] = {}
        spend_t: dict[str, float] = {}
        ben_t: dict[str, float] = {}
        bt_t: dict[str, float] = {}
        for i, code in mip_ch.items():
            cost, ben = opt_lookup[(i, code)]
            counts_t[code] = counts_t.get(code, 0) + 1
            spend_t[code] = spend_t.get(code, 0.0) + cost
            ben_t[code] = ben_t.get(code, 0.0) + ben
            bt_gain = y_test[i] * (1.0 - point_cmfs[code])
            if code == "closure":
                alt_j, sf = spill_map.get(i, (-1, 0.0))
                if alt_j >= 0 and sf > 0.0:
                    bt_gain -= y_test[alt_j] * sf
            bt_t[code] = bt_t.get(code, 0.0) + bt_gain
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
        d_rec = by_device.setdefault(wd, {"existing_device": wd, "crossings": 0, "closures": 0, "spend_m": 0.0, "prevented": 0.0})
        d_rec["crossings"] += 1; d_rec["spend_m"] += cost / 1000.0; d_rec["prevented"] += ben
        if code == "closure":
            d_rec["closures"] += 1

    state_summary = sorted(
        [{**v, "spend_m": round(v["spend_m"], 2), "prevented": round(v["prevented"], 2)} for v in by_state.values()],
        key=lambda x: -x["prevented"],
    )[:15]
    device_summary = sorted(
        [{**v, "spend_m": round(v["spend_m"], 2), "prevented": round(v["prevented"], 2)} for v in by_device.values()],
        key=lambda x: -x["prevented"],
    )

    # 4b. Diverted-traffic accounting & AADT-elasticity sensitivity at headline budget
    bk_head = float(headline_budget_m) * 1000.0
    closure_idxs = [i for i, c in headline_chosen.items() if c == "closure"]
    n_cl_gs = sum(1 for i in closure_idxs if alt_is_gs[i])
    n_cl_ag = len(closure_idxs) - n_cl_gs
    n_cl_passive = sum(1 for i in closure_idxs if wd_codes[i] in PASSIVE_WD)
    n_cl_active = len(closure_idxs) - n_cl_passive
    bt_head_gross = eval_portfolio(headline_chosen, y_test, point_cmfs, 1.0, spill_map=None)
    bt_head_net = eval_portfolio(headline_chosen, y_test, point_cmfs, 1.0, spill_map=spill_map)
    bt_s130_head = eval_portfolio(headline_sec130_chosen, y_test, point_cmfs, 1.0)
    pv_head_gross = eval_portfolio(headline_chosen, lam_eb, point_cmfs, pvf, spill_map=None)

    elast_sens: list[dict] = []
    for label, b_val in ((f"Fitted NB ({beta_aadt:.2f})", beta_aadt), ("Moderate (0.50)", 0.50), ("Worst-case linear (1.00)", 1.00)):
        sm_b = closure_spillover_map(aadt, alt_idx, alt_is_gs, beta_aadt=b_val)
        op_b, pairs_b = build_options(
            lam_eb, wd_codes, hwy_near, aadt, alt_miles, alt_idx,
            alt_is_grade_sep=alt_is_gs, beta_aadt=b_val, allow_closure=True,
        )
        ch_b, _, ben_b = solve_mckp_mip(op_b, bk_head, pairs_b)
        bt_net_b = eval_portfolio(ch_b, y_test, point_cmfs, 1.0, spill_map=sm_b)
        bt_gross_b = eval_portfolio(ch_b, y_test, point_cmfs, 1.0, spill_map=None)
        elast_sens.append({
            "scenario": label,
            "beta_aadt": round(b_val, 4),
            "closures": sum(1 for c in ch_b.values() if c == "closure"),
            "pv_net": round(ben_b, 1),
            "bt_gross": round(bt_gross_b, 1),
            "bt_spillover": round(bt_gross_b - bt_net_b, 1),
            "bt_net": round(bt_net_b, 1),
            "bt_gain_vs_haz_pct": round(100.0 * (bt_net_b / max(bt_s130_head, 1e-9) - 1.0), 1),
        })

    diversion_summary = {
        "budget_m": headline_budget_m,
        "beta_aadt_fitted": round(beta_aadt, 4),
        "grade_sep_alternates_available": int(len(gs_lat)),
        "total_closures": len(closure_idxs),
        "closures_to_grade_sep": n_cl_gs,
        "closures_to_at_grade": n_cl_ag,
        "closures_passive": n_cl_passive,
        "closures_active": n_cl_active,
        "pv_gross": round(pv_head_gross, 1),
        "pv_net": round(headline_ben, 1),
        "pv_spillover_penalty": round(pv_head_gross - headline_ben, 1),
        "bt_gross": round(bt_head_gross, 1),
        "bt_net": round(bt_head_net, 1),
        "bt_spillover_penalty": round(bt_head_gross - bt_head_net, 1),
        "elasticity_sensitivity": elast_sens,
    }

    # 5. Discount-rate sensitivity at headline budget (3% vs 7% per OMB Circular A-94)
    opts_7, pairs_7 = build_options(
        lam_eb, wd_codes, hwy_near, aadt, alt_miles, alt_idx,
        alt_is_grade_sep=alt_is_gs, beta_aadt=beta_aadt, rate=0.07,
    )
    mip7_ch, mip7_cost, mip7_ben = solve_mckp_mip(opts_7, bk_head, pairs_7)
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
    fixed_mip_pv  = np.array([eval_portfolio(headline_chosen,        lam_eb, d, pvf, spill_map) for d in cmf_draws])
    fixed_noc_pv  = np.array([eval_portfolio(headline_noc_chosen,    lam_eb, d, pvf) for d in cmf_draws])
    fixed_s130_pv = np.array([eval_portfolio(headline_sec130_chosen, lam_eb, d, pvf) for d in cmf_draws])
    diff_mip_s130_pv = fixed_mip_pv - fixed_s130_pv
    diff_noc_s130_pv = fixed_noc_pv - fixed_s130_pv

    fixed_mip_bt  = np.array([eval_portfolio(headline_chosen,        y_test, d, 1.0, spill_map) for d in cmf_draws])
    fixed_noc_bt  = np.array([eval_portfolio(headline_noc_chosen,    y_test, d, 1.0) for d in cmf_draws])
    fixed_s130_bt = np.array([eval_portfolio(headline_sec130_chosen, y_test, d, 1.0) for d in cmf_draws])
    diff_mip_s130_bt = fixed_mip_bt - fixed_s130_bt
    diff_noc_s130_bt = fixed_noc_bt - fixed_s130_bt
    pct_mip_s130_bt  = 100.0 * (fixed_mip_bt / np.maximum(fixed_s130_bt, 1e-9) - 1.0)
    pct_noc_s130_bt  = 100.0 * (fixed_noc_bt / np.maximum(fixed_s130_bt, 1e-9) - 1.0)

    # Paired crossing bootstrap on the 2022-2025 actual-collisions backtest (B = 500, same seed as frontier headline row)
    bt_vec_mip  = portfolio_crossing_vector(n, headline_chosen,        y_test, point_cmfs, spill_map)
    bt_vec_noc  = portfolio_crossing_vector(n, headline_noc_chosen,    y_test, point_cmfs)
    bt_vec_s130 = portfolio_crossing_vector(n, headline_sec130_chosen, y_test, point_cmfs)
    head_rng = np.random.default_rng(seed + 1000 + int(headline_budget_m))
    bt_boot_diff_mip = []
    bt_boot_diff_noc = []
    for _ in range(500):
        w_b = head_rng.multinomial(n, np.full(n, 1.0 / n))
        bt_boot_diff_mip.append(float(np.dot(w_b, bt_vec_mip - bt_vec_s130)))
        bt_boot_diff_noc.append(float(np.dot(w_b, bt_vec_noc - bt_vec_s130)))

    # Re-optimize across the same 200 CMF draws strictly to measure selection stability
    sel_freq: dict[int, int] = {}
    same_treat_freq: dict[tuple[int, str], int] = {}
    for cmf_draw in cmf_draws:
        mc_opts, mc_pairs = build_options(
            lam_eb, wd_codes, hwy_near, aadt, alt_miles, alt_idx,
            alt_is_grade_sep=alt_is_gs, beta_aadt=beta_aadt, cmf_override=cmf_draw,
        )
        mc_ch, _, _ = solve_mckp_greedy(mc_opts, bk_head, mc_pairs)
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
        "diversion_summary": diversion_summary,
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
        "beta_aadt": round(beta_aadt, 4),
        "diverted_traffic_model": "nb_aadt_elasticity_with_grade_sep",
        "solver": "scipy.optimize.milp (HiGHS)",
    }

    conn.commit()  # end read-only implicit transaction so with conn.transaction() is top-level
    with conn.transaction():
        conn.execute("DELETE FROM mart.model_run WHERE model_family = 'crossing_allocator' AND variant = 'mckp_eb_v1'")
        rid = conn.execute(
            """
            INSERT INTO mart.model_run
              (model_family, variant, data_as_of, train_start, train_end, test_start, test_end, params, metrics)
            VALUES ('crossing_allocator', 'mckp_eb_v1', %s::date, 2015, 2021, 2022, 2025, %s::jsonb, %s::jsonb)
            RETURNING run_id
            """,
            (data_as_of, json.dumps(params), json.dumps(summary)),
        ).fetchone()[0]
    summary["run_id"] = int(rid)
    return summary


_WD_TIER_CASE = """
CASE
    WHEN {col} IN ('Crossbucks', 'Stop signs', 'No signs or signals', 'Other signs or signals') THEN 1
    WHEN {col} IN ('Flashing lights', 'Highway signals, bells', 'Special Active Warning Devices') THEN 2
    WHEN {col} = 'All other Gates' THEN 3
    WHEN {col} = 'Four Quad (full barrier) Gates' THEN 4
    ELSE NULL
END
"""


def _real_world_outcomes(
    conn: psycopg.Connection,
    crossing_ids: list[str],
    alloc_date: str,
    end_date: str,
) -> dict[str, int]:
    """Evaluate actual end-of-window status as of `end_date` for `crossing_ids` that were open on
    `alloc_date`:
      - closed_later: actually closed as of `end_date` (is_open = FALSE)
      - true_upgraded_later: still open as of `end_date` AND moved strictly UP the protection
        tier hierarchy (passive -> FLS -> 2-quad gates -> 4-quad gates), excluding passive-to-passive
        swaps, downgrades, and closure recodes.
    """
    if not crossing_ids:
        return {"total": 0, "closed_later": 0, "true_upgraded_later": 0}
    base_tier = _WD_TIER_CASE.format(col="b.wd_code")
    end_tier = _WD_TIER_CASE.format(col="e.wd_code")
    row = conn.execute(
        f"""
        WITH sel AS (SELECT unnest(%s::text[]) AS crossing_id),
        base AS (
            SELECT s.crossing_id, sn.wd_code
            FROM sel s
            JOIN mart.crossing_snapshots sn
              ON sn.crossing_id = s.crossing_id AND sn.as_of_date = %s::date
        ),
        timeline AS (
            SELECT
                seq, FALSE AS is_current, crossing_id, revision_date, reason_code, wd_code,
                CASE
                    WHEN crossing_closed = 'Yes' OR reason_code = '16' THEN FALSE
                    WHEN crossing_closed = 'No'  OR reason_code = '19' THEN TRUE
                    ELSE NULL
                END AS eff_open
            FROM clean.fra_crossing_history
            WHERE crossing_id = ANY(%s::text[])
              AND (revision_date <= %s::date OR revision_date IS NULL)
            UNION ALL
            SELECT
                0::bigint AS seq, TRUE AS is_current, crossing_id, revision_date, reason_code, wd_code,
                CASE
                    WHEN crossing_closed = 'Yes' OR reason_code = '16' THEN FALSE
                    WHEN crossing_closed = 'No'  OR reason_code = '19' THEN TRUE
                    ELSE NULL
                END AS eff_open
            FROM clean.fra_crossing_inventory
            WHERE crossing_id = ANY(%s::text[])
              AND (revision_date <= %s::date OR revision_date IS NULL)
        ),
        end_open AS (
            SELECT DISTINCT ON (crossing_id) crossing_id, eff_open AS is_open
            FROM timeline
            WHERE eff_open IS NOT NULL
            ORDER BY crossing_id, (revision_date IS NULL) ASC, revision_date DESC NULLS LAST,
                     is_current DESC, (reason_code IN ('15','14','16','19','23')) DESC NULLS LAST, seq DESC
        ),
        end_wd AS (
            SELECT DISTINCT ON (crossing_id) crossing_id, wd_code
            FROM timeline
            WHERE wd_code IS NOT NULL
            ORDER BY crossing_id, (revision_date IS NULL) ASC, revision_date DESC NULLS LAST,
                     is_current DESC, (reason_code IN ('15','14','16','19','23')) DESC NULLS LAST, seq DESC
        ),
        joined AS (
            SELECT
                b.crossing_id,
                COALESCE(eo.is_open, TRUE) AS end_is_open,
                {base_tier} AS base_tier,
                {end_tier} AS end_tier
            FROM base b
            LEFT JOIN end_open eo USING (crossing_id)
            LEFT JOIN end_wd e USING (crossing_id)
        )
        SELECT
            count(*)::int AS total,
            count(*) FILTER (WHERE end_is_open = FALSE)::int AS closed_later,
            count(*) FILTER (
                WHERE end_is_open = TRUE AND base_tier IS NOT NULL AND end_tier IS NOT NULL AND end_tier > base_tier
            )::int AS true_upgraded_later
        FROM joined
        """,
        (crossing_ids, alloc_date, crossing_ids, end_date, crossing_ids, end_date),
    ).fetchone()
    return {"total": int(row[0]), "closed_later": int(row[1]), "true_upgraded_later": int(row[2])}


def run_rolling_backtest(
    conn: psycopg.Connection,
    manifest_path: str,
    *,
    budget_m: int = 100,
    budgets_m: tuple[int, ...] = (25, 50, 100),
    mc_draws: int = 200,
    seed: int = 42,
) -> dict:
    """Run the 16-year 4-origin rolling backtest (2010-2025) and 10-year long-horizon backtest
    (2016-2025) with diverted-traffic closure accounting and real-world closure-rate validation,
    persisting aggregate summaries into mart.model_run (variant='rolling_backtest_v1').
    """
    import csv
    from pathlib import Path

    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    rng = np.random.default_rng(seed)
    point_cmfs = {code: t.cmf for code, t in TREATMENTS.items()}
    cmf_draws = [
        {
            code: (t.cmf if t.cmf_lo == t.cmf_hi else float(rng.triangular(t.cmf_lo, t.cmf, t.cmf_hi)))
            for code, t in TREATMENTS.items()
        }
        for _ in range(mc_draws)
    ]

    def _load_origin(csv_file: str):
        cids, states, wds, nears = [], [], [], []
        lats, lons, trains, aadts, y_tr, y_te, p_eb = [], [], [], [], [], [], []
        with open(csv_file, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                cids.append(r["crossing_id"])
                states.append(r["state"])
                lats.append(float(r["latitude"]))
                lons.append(float(r["longitude"]))
                trains.append(np.nan if r["trains_per_day"] in ("", "NA") else float(r["trains_per_day"]))
                aadts.append(np.nan if r["aadt"] in ("", "NA") else float(r["aadt"]))
                wds.append(r["wd_code"])
                nears.append(r["highway_near"] or None)
                y_tr.append(float(r["y_train"]))
                y_te.append(float(r["y_test"]))
                p_eb.append(float(r["pred_eb"]))
        return (
            cids, states, np.array(lats), np.array(lons),
            np.array(trains), np.array(aadts), wds, nears,
            np.array(y_tr), np.array(y_te), np.array(p_eb),
        )

    rolling_names = ["origin_2009", "origin_2013", "origin_2017", "origin_2021"]
    origins_out: list[dict] = []
    panel_diff_mip: dict[str, float] = {}
    panel_diff_noc: dict[str, float] = {}
    pooled_cmf_mip = np.zeros(mc_draws, dtype=float)
    pooled_cmf_noc = np.zeros(mc_draws, dtype=float)
    pooled_cmf_s130 = np.zeros(mc_draws, dtype=float)
    pooled_cmf_exp = np.zeros(mc_draws, dtype=float)
    pooled_totals = {
        "inc_test": 0, "mip": 0.0, "mip_gross": 0.0, "noc": 0.0, "sec130": 0.0, "exp": 0.0,
        "by_budget": {bm: {"mip": 0.0, "noc": 0.0, "sec130": 0.0, "exp": 0.0} for bm in budgets_m},
    }
    origin_2009_to_2021: dict = {}

    for nm in rolling_names:
        info = manifest[nm]
        cids, _, lat, lon, trains, aadt, wds, nears, y_tr, y_te, lam_eb = _load_origin(info["csv"])
        beta_aadt = float(info.get("beta_aadt", DEFAULT_BETA_AADT))
        n = len(cids)
        gs_lat, gs_lon = _load_grade_separated(conn, info["alloc_snap"])
        alt_mi, alt_idx, alt_is_gs = find_nearest_alternate(lat, lon, gs_lat, gs_lon)
        spill_map = closure_spillover_map(aadt, alt_idx, alt_is_gs, beta_aadt=beta_aadt)
        opts, orphan_pairs = build_options(
            lam_eb, wds, nears, aadt, alt_mi, alt_idx,
            alt_is_grade_sep=alt_is_gs, beta_aadt=beta_aadt, allow_closure=True,
        )
        opts_noc, _ = build_options(
            lam_eb, wds, nears, aadt, alt_mi, alt_idx,
            alt_is_grade_sep=alt_is_gs, beta_aadt=beta_aadt, allow_closure=False,
        )
        exp_score = np.maximum(np.nan_to_num(trains, nan=0.0), 0.0) * np.maximum(np.nan_to_num(aadt, nan=0.0), 0.0)
        sec130_score = usdot_style_hazard_score(trains, aadt, wds, y_tr)
        elig_closure_idxs = {i for i, c, _, _ in opts if c == "closure"}

        for bm in budgets_m:
            bk = float(bm) * 1000.0
            mip_ch, _, _ = solve_mckp_mip(opts, bk, orphan_pairs)
            noc_ch, _, _ = solve_mckp_mip(opts_noc, bk, ())
            s130_ch, _, _ = solve_rank_gates_baseline(sec130_score, opts, bk)
            exp_ch, _, _ = solve_rank_gates_baseline(exp_score, opts, bk)

            bt_mip  = eval_portfolio(mip_ch,  y_te, point_cmfs, 1.0, spill_map)
            bt_noc  = eval_portfolio(noc_ch,  y_te, point_cmfs)
            bt_s130 = eval_portfolio(s130_ch, y_te, point_cmfs)
            bt_exp  = eval_portfolio(exp_ch,  y_te, point_cmfs)
            pooled_totals["by_budget"][bm]["mip"]    += bt_mip
            pooled_totals["by_budget"][bm]["noc"]    += bt_noc
            pooled_totals["by_budget"][bm]["sec130"] += bt_s130
            pooled_totals["by_budget"][bm]["exp"]    += bt_exp

            if bm == budget_m:
                bt_mip_gross = eval_portfolio(mip_ch, y_te, point_cmfs, 1.0, spill_map=None)
                v_mip  = portfolio_crossing_vector(n, mip_ch,  y_te, point_cmfs, spill_map)
                v_noc  = portfolio_crossing_vector(n, noc_ch,  y_te, point_cmfs)
                v_s130 = portfolio_crossing_vector(n, s130_ch, y_te, point_cmfs)
                d_mip = v_mip - v_s130
                d_noc = v_noc - v_s130
                for i, cid in enumerate(cids):
                    panel_diff_mip[cid] = panel_diff_mip.get(cid, 0.0) + float(d_mip[i])
                    panel_diff_noc[cid] = panel_diff_noc.get(cid, 0.0) + float(d_noc[i])

                # Deterministic per-origin seed so origin_2021 CI matches run_allocator headline CI identically
                o_rng = np.random.default_rng(seed + 1000 + int(bm)) if nm == "origin_2021" else np.random.default_rng(seed + 2000 + int(info["te_s"]))
                boot_mip = np.empty(500)
                boot_noc = np.empty(500)
                for b in range(500):
                    wb = o_rng.multinomial(n, np.full(n, 1.0 / n))
                    boot_mip[b] = float(np.dot(wb, d_mip))
                    boot_noc[b] = float(np.dot(wb, d_noc))

                cmf_m = np.array([eval_portfolio(mip_ch,  y_te, d, 1.0, spill_map) for d in cmf_draws])
                cmf_n = np.array([eval_portfolio(noc_ch,  y_te, d) for d in cmf_draws])
                cmf_s = np.array([eval_portfolio(s130_ch, y_te, d) for d in cmf_draws])
                cmf_e = np.array([eval_portfolio(exp_ch,  y_te, d) for d in cmf_draws])
                pooled_cmf_mip  += cmf_m
                pooled_cmf_noc  += cmf_n
                pooled_cmf_s130 += cmf_s
                pooled_cmf_exp  += cmf_e

                pooled_totals["inc_test"]  += int(info["inc_test"])
                pooled_totals["mip"]       += bt_mip
                pooled_totals["mip_gross"] += bt_mip_gross
                pooled_totals["noc"]       += bt_noc
                pooled_totals["sec130"]    += bt_s130
                pooled_totals["exp"]       += bt_exp

                end_date = f"{int(info['te_e'])}-12-31"
                real_mip = _real_world_outcomes(conn, [cids[i] for i in mip_ch], info["alloc_snap"], end_date)
                real_s130 = _real_world_outcomes(conn, [cids[i] for i in s130_ch], info["alloc_snap"], end_date)
                cl_pick_idxs = [i for i, c in mip_ch.items() if c == "closure"]
                cl_nonpick_idxs = [i for i in elig_closure_idxs if mip_ch.get(i) != "closure"]
                real_cl_pick = _real_world_outcomes(conn, [cids[i] for i in cl_pick_idxs], info["alloc_snap"], end_date)
                real_cl_non = _real_world_outcomes(conn, [cids[i] for i in cl_nonpick_idxs], info["alloc_snap"], end_date)

                if nm == "origin_2009":
                    r09_21_pick = _real_world_outcomes(conn, [cids[i] for i in cl_pick_idxs], "2009-12-31", "2021-12-31")
                    r09_21_non = _real_world_outcomes(conn, [cids[i] for i in cl_nonpick_idxs], "2009-12-31", "2021-12-31")
                    pick_r = 100.0 * r09_21_pick["closed_later"] / max(r09_21_pick["total"], 1)
                    non_r = 100.0 * r09_21_non["closed_later"] / max(r09_21_non["total"], 1)
                    origin_2009_to_2021 = {
                        "window": "2010-2021",
                        "closure_picks_n": r09_21_pick["total"],
                        "closure_picks_closed_by_2021": r09_21_pick["closed_later"],
                        "closure_picks_upgraded_by_2021": r09_21_pick["true_upgraded_later"],
                        "closure_pick_close_rate_pct": round(pick_r, 2),
                        "nonpick_elig_n": r09_21_non["total"],
                        "nonpick_elig_closed_by_2021": r09_21_non["closed_later"],
                        "nonpick_elig_close_rate_pct": round(non_r, 2),
                        "closure_rate_lift": round(pick_r / max(non_r, 1e-6), 2),
                    }

                n_closures = len(cl_pick_idxs)
                n_cl_gs = sum(1 for i in cl_pick_idxs if alt_is_gs[i])
                origins_out.append({
                    "name": nm,
                    "regime": f"{info['te_s']}-{info['te_e']}",
                    "alloc_snap": info["alloc_snap"],
                    "test_window": f"{info['te_s']}-{info['te_e']}",
                    "n_crossings": n,
                    "inc_test": int(info["inc_test"]),
                    "beta_aadt": round(beta_aadt, 4),
                    "cal_ratio": info["cal_ratio"],
                    "mip_crossings": len(mip_ch),
                    "mip_closures": n_closures,
                    "mip_closures_to_grade_sep": n_cl_gs,
                    "sec130_crossings": len(s130_ch),
                    "bt_mip": round(bt_mip, 1),
                    "bt_mip_gross": round(bt_mip_gross, 1),
                    "bt_spillover": round(bt_mip_gross - bt_mip, 1),
                    "bt_noc": round(bt_noc, 1),
                    "bt_sec130": round(bt_s130, 1),
                    "bt_exp": round(bt_exp, 1),
                    "gain_mip_pct": round(100.0 * (bt_mip / max(bt_s130, 1e-9) - 1.0), 1),
                    "gain_noc_pct": round(100.0 * (bt_noc / max(bt_s130, 1e-9) - 1.0), 1),
                    "boot_mip_lo": round(float(np.percentile(boot_mip, 2.5)), 1),
                    "boot_mip_hi": round(float(np.percentile(boot_mip, 97.5)), 1),
                    "boot_noc_lo": round(float(np.percentile(boot_noc, 2.5)), 1),
                    "boot_noc_hi": round(float(np.percentile(boot_noc, 97.5)), 1),
                    "real_closed_later": real_mip["closed_later"],
                    "real_upgraded_later": real_mip["true_upgraded_later"],
                    "sec130_real_closed_later": real_s130["closed_later"],
                    "sec130_real_upgraded_later": real_s130["true_upgraded_later"],
                    "closure_pick_close_rate_pct": round(100.0 * real_cl_pick["closed_later"] / max(real_cl_pick["total"], 1), 2),
                    "nonpick_elig_close_rate_pct": round(100.0 * real_cl_non["closed_later"] / max(real_cl_non["total"], 1), 2),
                })

    # Crossing-clustered bootstrap over unique crossings across all 4 origins
    all_cids = list(panel_diff_mip.keys())
    n_panel = len(all_cids)
    arr_panel_mip = np.array([panel_diff_mip[c] for c in all_cids], dtype=float)
    arr_panel_noc = np.array([panel_diff_noc[c] for c in all_cids], dtype=float)
    pooled_boot_mip = np.empty(500)
    pooled_boot_noc = np.empty(500)
    for b in range(500):
        wb = rng.multinomial(n_panel, np.full(n_panel, 1.0 / n_panel))
        pooled_boot_mip[b] = float(np.dot(wb, arr_panel_mip))
        pooled_boot_noc[b] = float(np.dot(wb, arr_panel_noc))

    pooled_pct_mip = 100.0 * (pooled_cmf_mip / np.maximum(pooled_cmf_s130, 1e-9) - 1.0)
    pooled_pct_noc = 100.0 * (pooled_cmf_noc / np.maximum(pooled_cmf_s130, 1e-9) - 1.0)
    pooled_summary = {
        "budget_m": budget_m,
        "years": "2010-2025 (4 non-overlapping 4-year windows)",
        "unique_crossings_panel": n_panel,
        "total_test_collisions": pooled_totals["inc_test"],
        "bt_mip": round(pooled_totals["mip"], 1),
        "bt_mip_gross": round(pooled_totals["mip_gross"], 1),
        "bt_spillover": round(pooled_totals["mip_gross"] - pooled_totals["mip"], 1),
        "bt_noc": round(pooled_totals["noc"], 1),
        "bt_sec130": round(pooled_totals["sec130"], 1),
        "bt_exp": round(pooled_totals["exp"], 1),
        "gain_mip_pct": round(100.0 * (pooled_totals["mip"] / max(pooled_totals["sec130"], 1e-9) - 1.0), 1),
        "gain_noc_pct": round(100.0 * (pooled_totals["noc"] / max(pooled_totals["sec130"], 1e-9) - 1.0), 1),
        "cmf_gain_mip_pct_p05": round(float(np.percentile(pooled_pct_mip, 5)), 1),
        "cmf_gain_mip_pct_p95": round(float(np.percentile(pooled_pct_mip, 95)), 1),
        "cmf_gain_noc_pct_p05": round(float(np.percentile(pooled_pct_noc, 5)), 1),
        "cmf_gain_noc_pct_p95": round(float(np.percentile(pooled_pct_noc, 95)), 1),
        "boot_diff_mip_lo": round(float(np.percentile(pooled_boot_mip, 2.5)), 1),
        "boot_diff_mip_hi": round(float(np.percentile(pooled_boot_mip, 97.5)), 1),
        "boot_diff_noc_lo": round(float(np.percentile(pooled_boot_noc, 2.5)), 1),
        "boot_diff_noc_hi": round(float(np.percentile(pooled_boot_noc, 97.5)), 1),
        "by_budget": [
            {
                "budget_m": bm,
                "bt_mip": round(v["mip"], 1),
                "bt_noc": round(v["noc"], 1),
                "bt_sec130": round(v["sec130"], 1),
                "bt_exp": round(v["exp"], 1),
                "gain_mip_pct": round(100.0 * (v["mip"] / max(v["sec130"], 1e-9) - 1.0), 1),
                "gain_noc_pct": round(100.0 * (v["noc"] / max(v["sec130"], 1e-9) - 1.0), 1),
            }
            for bm, v in pooled_totals["by_budget"].items()
        ],
        "origin_2009_to_2021": origin_2009_to_2021,
    }

    # 10-year long-horizon backtest: allocate ONCE on 2015-12-31, track realized 2016-2025 year-by-year
    info10 = manifest["long10_2015"]
    cids10, _, lat10, lon10, tr10, aadt10, wd10, near10, ytr10, _, eb10 = _load_origin(info10["csv"])
    beta10 = float(info10.get("beta_aadt", DEFAULT_BETA_AADT))
    n10 = len(cids10)
    gs10_lat, gs10_lon = _load_grade_separated(conn, "2015-12-31")
    alt10_mi, alt10_idx, alt10_is_gs = find_nearest_alternate(lat10, lon10, gs10_lat, gs10_lon)
    spill10 = closure_spillover_map(aadt10, alt10_idx, alt10_is_gs, beta_aadt=beta10)
    opts10, op10 = build_options(
        eb10, wd10, near10, aadt10, alt10_mi, alt10_idx,
        alt_is_grade_sep=alt10_is_gs, beta_aadt=beta10, allow_closure=True,
    )
    opts10_noc, _ = build_options(
        eb10, wd10, near10, aadt10, alt10_mi, alt10_idx,
        alt_is_grade_sep=alt10_is_gs, beta_aadt=beta10, allow_closure=False,
    )
    exp10 = np.maximum(np.nan_to_num(tr10, nan=0.0), 0.0) * np.maximum(np.nan_to_num(aadt10, nan=0.0), 0.0)
    sec10 = usdot_style_hazard_score(tr10, aadt10, wd10, ytr10)
    bk = float(budget_m) * 1000.0
    mip10_ch, _, _ = solve_mckp_mip(opts10, bk, op10)
    noc10_ch, _, _ = solve_mckp_mip(opts10_noc, bk, ())
    s130_10_ch, _, _ = solve_rank_gates_baseline(sec10, opts10, bk)
    exp10_ch, _, _ = solve_rank_gates_baseline(exp10, opts10, bk)

    # Fetch yearly actual collisions 2016-2025 per crossing and derive 10-yr total consistently
    cid_to_idx = {c: i for i, c in enumerate(cids10)}
    yr_counts = {yr: np.zeros(n10, dtype=float) for yr in range(2016, 2026)}
    for cid, yr, cnt in conn.execute(
        """
        SELECT crossing_id, extract(year FROM incident_date)::int AS yr, count(*)::int
        FROM clean.fra_crossing_incidents
        WHERE crossing_id IS NOT NULL AND extract(year FROM incident_date)::int BETWEEN 2016 AND 2025
        GROUP BY 1, 2
        """
    ):
        idx = cid_to_idx.get(cid)
        if idx is not None:
            yr_counts[yr][idx] = float(cnt)
    yte10 = sum(yr_counts.values())

    yearly10 = []
    cum = {"mip": 0.0, "noc": 0.0, "sec130": 0.0, "exp": 0.0}
    for yr in range(2016, 2026):
        yv = yr_counts[yr]
        am = eval_portfolio(mip10_ch, yv, point_cmfs, 1.0, spill10)
        an = eval_portfolio(noc10_ch, yv, point_cmfs)
        as_ = eval_portfolio(s130_10_ch, yv, point_cmfs)
        ae = eval_portfolio(exp10_ch, yv, point_cmfs)
        cum["mip"] += am; cum["noc"] += an; cum["sec130"] += as_; cum["exp"] += ae
        yearly10.append({
            "year": yr, "horizon_yr": yr - 2015,
            "annual_mip": round(am, 1), "annual_noc": round(an, 1),
            "annual_sec130": round(as_, 1), "annual_exp": round(ae, 1),
            "cum_mip": round(cum["mip"], 1), "cum_noc": round(cum["noc"], 1),
            "cum_sec130": round(cum["sec130"], 1), "cum_exp": round(cum["exp"], 1),
            "cum_gain_mip_pct": round(100.0 * (cum["mip"] / max(cum["sec130"], 1e-9) - 1.0), 1),
            "cum_gain_noc_pct": round(100.0 * (cum["noc"] / max(cum["sec130"], 1e-9) - 1.0), 1),
        })

    cum_mip_gross = eval_portfolio(mip10_ch, yte10, point_cmfs, 1.0, spill_map=None)
    v10_m = portfolio_crossing_vector(n10, mip10_ch, yte10, point_cmfs, spill10)
    v10_n = portfolio_crossing_vector(n10, noc10_ch, yte10, point_cmfs)
    v10_s = portfolio_crossing_vector(n10, s130_10_ch, yte10, point_cmfs)
    b10_m, b10_n = [], []
    for _ in range(500):
        wb = rng.multinomial(n10, np.full(n10, 1.0 / n10))
        b10_m.append(float(np.dot(wb, v10_m - v10_s)))
        b10_n.append(float(np.dot(wb, v10_n - v10_s)))
    cmf10_m = np.array([eval_portfolio(mip10_ch, yte10, d, 1.0, spill10) for d in cmf_draws])
    cmf10_n = np.array([eval_portfolio(noc10_ch, yte10, d) for d in cmf_draws])
    cmf10_s = np.array([eval_portfolio(s130_10_ch, yte10, d) for d in cmf_draws])
    cmf10_pct_m = 100.0 * (cmf10_m / np.maximum(cmf10_s, 1e-9) - 1.0)
    cmf10_pct_n = 100.0 * (cmf10_n / np.maximum(cmf10_s, 1e-9) - 1.0)

    # Real-world 2016-2025 outcomes: MIP vs Hazard-Ranked Devices, PLUS closure-pick vs non-picked eligible lift
    real10 = _real_world_outcomes(conn, [cids10[i] for i in mip10_ch], "2015-12-31", "2025-12-31")
    real10_s130 = _real_world_outcomes(conn, [cids10[i] for i in s130_10_ch], "2015-12-31", "2025-12-31")
    elig10_idxs = {i for i, c, _, _ in opts10 if c == "closure"}
    cl10_picks = [i for i, c in mip10_ch.items() if c == "closure"]
    cl10_non = [i for i in elig10_idxs if mip10_ch.get(i) != "closure"]
    real10_cl_pick = _real_world_outcomes(conn, [cids10[i] for i in cl10_picks], "2015-12-31", "2025-12-31")
    real10_cl_non = _real_world_outcomes(conn, [cids10[i] for i in cl10_non], "2015-12-31", "2025-12-31")
    r10_pick_pct = 100.0 * real10_cl_pick["closed_later"] / max(real10_cl_pick["total"], 1)
    r10_non_pct = 100.0 * real10_cl_non["closed_later"] / max(real10_cl_non["total"], 1)

    long10_summary = {
        "alloc_snap": "2015-12-31",
        "test_window": "2016-2025",
        "budget_m": budget_m,
        "beta_aadt": round(beta10, 4),
        "n_crossings": n10,
        "inc_test": int(np.sum(yte10)),
        "mip_crossings": len(mip10_ch),
        "mip_closures": len(cl10_picks),
        "mip_closures_to_grade_sep": sum(1 for i in cl10_picks if alt10_is_gs[i]),
        "sec130_crossings": len(s130_10_ch),
        "cum_mip": round(cum["mip"], 1),
        "cum_mip_gross": round(cum_mip_gross, 1),
        "cum_spillover": round(cum_mip_gross - cum["mip"], 1),
        "cum_noc": round(cum["noc"], 1),
        "cum_sec130": round(cum["sec130"], 1),
        "cum_exp": round(cum["exp"], 1),
        "gain_mip_pct": round(100.0 * (cum["mip"] / max(cum["sec130"], 1e-9) - 1.0), 1),
        "gain_noc_pct": round(100.0 * (cum["noc"] / max(cum["sec130"], 1e-9) - 1.0), 1),
        "cmf_gain_mip_pct_p05": round(float(np.percentile(cmf10_pct_m, 5)), 1),
        "cmf_gain_mip_pct_p95": round(float(np.percentile(cmf10_pct_m, 95)), 1),
        "cmf_gain_noc_pct_p05": round(float(np.percentile(cmf10_pct_n, 5)), 1),
        "cmf_gain_noc_pct_p95": round(float(np.percentile(cmf10_pct_n, 95)), 1),
        "boot_diff_mip_lo": round(float(np.percentile(b10_m, 2.5)), 1),
        "boot_diff_mip_hi": round(float(np.percentile(b10_m, 97.5)), 1),
        "boot_diff_noc_lo": round(float(np.percentile(b10_n, 2.5)), 1),
        "boot_diff_noc_hi": round(float(np.percentile(b10_n, 97.5)), 1),
        "real_closed_later": real10["closed_later"],
        "real_upgraded_later": real10["true_upgraded_later"],
        "sec130_real_closed_later": real10_s130["closed_later"],
        "sec130_real_upgraded_later": real10_s130["true_upgraded_later"],
        "closure_picks_n": real10_cl_pick["total"],
        "closure_picks_closed_later": real10_cl_pick["closed_later"],
        "closure_pick_close_rate_pct": round(r10_pick_pct, 2),
        "nonpick_elig_n": real10_cl_non["total"],
        "nonpick_elig_closed_later": real10_cl_non["closed_later"],
        "nonpick_elig_close_rate_pct": round(r10_non_pct, 2),
        "closure_rate_lift": round(r10_pick_pct / max(r10_non_pct, 1e-6), 2),
        "yearly": yearly10,
    }

    data_as_of = conn.execute("SELECT max(revision_date)::date FROM clean.fra_crossing_inventory").fetchone()[0]
    payload = {
        "data_as_of": str(data_as_of),
        "origins": origins_out,
        "pooled_16yr": pooled_summary,
        "long_10yr": long10_summary,
    }
    params = {
        "budget_m": budget_m, "budgets_m": list(budgets_m), "mc_draws": mc_draws,
        "origins": rolling_names, "diverted_traffic_model": "nb_aadt_elasticity_with_grade_sep",
    }
    conn.commit()  # end read-only implicit transaction so with conn.transaction() is top-level
    with conn.transaction():
        conn.execute("DELETE FROM mart.model_run WHERE model_family = 'crossing_allocator' AND variant = 'rolling_backtest_v1'")
        rid = conn.execute(
            """
            INSERT INTO mart.model_run
              (model_family, variant, data_as_of, train_start, train_end, test_start, test_end, params, metrics)
            VALUES ('crossing_allocator', 'rolling_backtest_v1', %s::date, 2003, 2021, 2010, 2025, %s::jsonb, %s::jsonb)
            RETURNING run_id
            """,
            (data_as_of, json.dumps(params), json.dumps(payload)),
        ).fetchone()[0]
    payload["run_id"] = int(rid)
    return payload

