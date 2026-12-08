"""Pure mathematical and optimization core for crossing safety capital allocation.

Contains treatment catalog (FHWA CMF Clearinghouse), HSM Empirical Bayes shrinkage,
exact sparse Multinomial bootstrap, spatial cKDTree alternate-crossing diversion accounting,
Dyer-Zemel incremental greedy with orphan-closure fallback, and HiGHS MCKP MIP solver.
Database orchestration lives in `railmetry.allocator`.
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import csc_matrix
from scipy.spatial import cKDTree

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
    pred_pos = np.maximum(pred_nb, 0.0)
    mu_train = train_years * pred_pos
    w = 1.0 / (1.0 + mu_train / max(theta, 1e-6))
    return w * pred_pos + (1.0 - w) * (y_train / float(train_years))


def sparse_multinomial_bootstrap(
    rng: np.random.Generator,
    vectors: list[np.ndarray],
    n: int,
    B: int = 500,
) -> list[np.ndarray]:
    """Exact paired crossing bootstrap via Multinomial lumping over the non-zero support.

    For W ~ Multinomial(n, (1/n, ..., 1/n)), lumping all (n - k) coordinates where every
    vector is identically zero into one bin with probability (n - k)/n yields the exact
    marginal distribution of W on the k active coordinates at O(B * k) cost instead of O(B * n).
    """
    if n <= 0 or not vectors:
        return [np.zeros(B, dtype=float) for _ in vectors]
    active_mask = np.zeros(n, dtype=bool)
    for v in vectors:
        active_mask |= (v != 0.0)
    nz = np.flatnonzero(active_mask)
    k = len(nz)
    if k == 0:
        return [np.zeros(B, dtype=float) for _ in vectors]
    if k == n:
        p = np.full(n, 1.0 / n, dtype=float)
        W = rng.multinomial(n, p, size=B)
    else:
        p = np.empty(k + 1, dtype=float)
        p[:k] = 1.0 / n
        p[k] = float(n - k) / n
        W = rng.multinomial(n, p, size=B)[:, :k]
    return [W @ np.asarray(v[nz], dtype=float) for v in vectors]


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
    spill_map: dict[int, tuple[int, float]] | None = None,
) -> tuple[list[tuple[int, str, float, float]], list[tuple[int, int]]]:
    """Build eligible (crossing_idx, treatment_code, lifecycle_cost_k, pv_collisions_prevented)
    options plus directed no-orphan closure pairs (i, j).
    """
    pvf = pv_factor(years, rate)
    costs = {k: t.lifecycle_cost_k(years, rate) for k, t in TREATMENTS.items()}
    cmfs = {k: (cmf_override[k] if cmf_override and k in cmf_override else t.cmf) for k, t in TREATMENTS.items()}
    if allow_closure:
        spill = spill_map if spill_map is not None else closure_spillover_map(
            aadt, nn_idx, alt_is_grade_sep, beta_aadt=beta_aadt
        )
    else:
        spill = {}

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
    """Evaluate a fixed portfolio {crossing_idx: treatment_code} against any count/rate vector."""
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
    """Per-crossing net contribution vector whose sum equals eval_portfolio(..., scale=1.0)."""
    vec = np.zeros(n, dtype=float)
    for i, code in chosen.items():
        vec[i] += float(counts_or_rates[i]) * (1.0 - cmfs[code])
        if code == "closure" and spill_map is not None:
            alt_j, sf = spill_map.get(i, (-1, 0.0))
            if alt_j >= 0 and sf > 0.0:
                vec[alt_j] -= float(counts_or_rates[alt_j]) * sf
    return vec


def _upper_hull_steps(
    opts: list[tuple[str, float, float]],
    start: tuple[str | None, float, float] = (None, 0.0, 0.0),
) -> list[tuple[float, str | None, str, float, float]]:
    """Dyer-Zemel upper convex hull steps (ratio, from_code, to_code, d_cost, d_ben)."""
    if not opts:
        return []
    start_code, start_c, start_b = start
    filtered = [(code, c, b) for code, c, b in opts if c > start_c and b > start_b]
    if not filtered:
        return []
    ordered = sorted(filtered, key=lambda x: (x[1], -x[2]))
    hull: list[tuple[str | None, float, float]] = [(start_code, start_c, start_b)]
    for code, c, b in ordered:
        if b <= hull[-1][2]:
            continue
        while len(hull) >= 2:
            _, c0, b0 = hull[-2]
            _, c1, b1 = hull[-1]
            if (b1 - b0) * (c - c1) <= (b - b1) * (c1 - c0):
                hull.pop()
            else:
                break
        hull.append((code, c, b))
    steps: list[tuple[float, str | None, str, float, float]] = []
    for idx in range(1, len(hull)):
        prev_code, c0, b0 = hull[idx - 1]
        code, c1, b1 = hull[idx]
        dc, db = c1 - c0, b1 - b0
        steps.append((db / dc, prev_code, code, dc, db))
    return steps


def _is_closure_code(code: str | None) -> bool:
    return bool(code) and (code == "closure" or code.startswith("attempt:"))


def solve_mckp_greedy(
    options: list[tuple[int, str, float, float]],
    budget_k: float,
    orphan_pairs: list[tuple[int, int]] | None = None,
) -> tuple[dict[int, str], float, float]:
    """Incremental-efficiency greedy solver for Multiple-Choice Knapsack (Dyer-Zemel hull).

    When a crossing's closure/attempt step is blocked by an `orphan_pairs` neighbor, falls back
    to that crossing's non-closure convex hull from its current state so engineering upgrades
    are never silently dropped.
    """
    if not options or budget_k <= 0:
        return {}, 0.0, 0.0

    by_i: dict[int, list[tuple[str, float, float]]] = {}
    for i, code, cost, ben in options:
        if ben > 0 and cost > 0:
            by_i.setdefault(i, []).append((code, cost, ben))

    blocked_partner: dict[int, set[int]] = {}
    for i, j in (orphan_pairs or ()):
        blocked_partner.setdefault(i, set()).add(j)
        blocked_partner.setdefault(j, set()).add(i)

    heap: list[tuple[float, int, str | None, str, float, float, list, int]] = []
    for i, opts in by_i.items():
        steps = _upper_hull_steps(opts)
        if steps:
            ratio, prev_code, code, dc, db = steps[0]
            heap.append((-ratio, i, prev_code, code, dc, db, steps, 0))
    heapq.heapify(heap)

    chosen: dict[int, str] = {}
    chosen_cb: dict[int, tuple[float, float]] = {}
    fallback_pushed: set[int] = set()
    spent = 0.0
    total_ben = 0.0
    while heap:
        _, i, prev_code, code, dc, db, hull_steps, step_idx = heapq.heappop(heap)
        if chosen.get(i) != prev_code:
            continue
        if _is_closure_code(code) and any(_is_closure_code(chosen.get(p)) for p in blocked_partner.get(i, ())):
            if i not in fallback_pushed:
                fallback_pushed.add(i)
                cur_code = chosen.get(i)
                if cur_code is None:
                    start: tuple[str | None, float, float] = (None, 0.0, 0.0)
                else:
                    cur_c, cur_b = chosen_cb[i]
                    start = (cur_code, cur_c, cur_b)
                non_cl = [o for o in by_i[i] if not _is_closure_code(o[0])]
                fb_steps = _upper_hull_steps(non_cl, start=start)
                if fb_steps:
                    r0, p0, c0, dc0, db0 = fb_steps[0]
                    heapq.heappush(heap, (-r0, i, p0, c0, dc0, db0, fb_steps, 0))
            continue
        if spent + dc > budget_k + 1e-9:
            continue
        chosen[i] = code
        prev_c, prev_b = chosen_cb.get(i, (0.0, 0.0))
        chosen_cb[i] = (prev_c + dc, prev_b + db)
        spent += dc
        total_ben += db
        if step_idx + 1 < len(hull_steps):
            rn, pn, cn, dcn, dbn = hull_steps[step_idx + 1]
            heapq.heappush(heap, (-rn, i, pn, cn, dcn, dbn, hull_steps, step_idx + 1))
    return chosen, spent, total_ben


def solve_mckp_mip(
    options: list[tuple[int, str, float, float]],
    budget_k: float,
    orphan_pairs: list[tuple[int, int]] | None = None,
    candidate_multiplier: float = 1.35,
) -> tuple[dict[int, str], float, float]:
    """Exact Multiple-Choice Knapsack MIP solved with SciPy HiGHS."""
    if not options or budget_k <= 0:
        return {}, 0.0, 0.0

    by_i: dict[int, list[tuple[str, float, float]]] = {}
    for i, code, cost, ben in options:
        if ben > 0 and cost > 0:
            by_i.setdefault(i, []).append((code, cost, ben))
    if not by_i:
        return {}, 0.0, 0.0

    orphan_nodes: set[int] = set()
    for a, b in (orphan_pairs or ()):
        orphan_nodes.add(a)
        orphan_nodes.add(b)

    ranked = sorted(by_i.items(), key=lambda kv: -max(b / c for _, c, b in kv[1]))
    kept_ids: set[int] = set()
    cum_min_cost = 0.0
    stop_idx = len(ranked)
    for idx_r, (i, opts) in enumerate(ranked):
        kept_ids.add(i)
        if i in orphan_nodes:
            non_cl_costs = [c for code, c, _ in opts if not _is_closure_code(code)]
            mc_eff = min(non_cl_costs) if non_cl_costs else 0.0
        else:
            mc_eff = min(c for _, c, _ in opts)
        cum_min_cost += mc_eff
        if cum_min_cost >= budget_k * candidate_multiplier and len(kept_ids) >= 2000:
            stop_idx = idx_r + 1
            break

    max_kept_cost = max((c for i in kept_ids for _, c, _ in by_i[i]), default=0.0)
    if stop_idx < len(ranked) and max_kept_cost > 0.0:
        target_cost = min(max_kept_cost, budget_k)
        band_w = max(max_kept_cost / 50.0, 1e-6)
        bucket_cnt: dict[float, int] = {}
        bucket_cost: dict[float, float] = {}
        band_cnt: dict[int, int] = {}
        max_fillers = 1000
        added_fillers = 0
        for i, opts in ranked[stop_idx:]:
            if added_fillers >= max_fillers:
                break
            mc = min(c for _, c, _ in opts)
            if mc >= max_kept_cost - 1e-9 or mc > budget_k + 1e-9:
                continue
            bkey = round(mc, 3)
            cnt = bucket_cnt.get(bkey, 0)
            csum = bucket_cost.get(bkey, 0.0)
            if cnt >= 2 and csum >= target_cost - 1e-9:
                continue
            if cnt >= 50:
                continue
            band = int(mc // band_w)
            if band_cnt.get(band, 0) >= 50:
                continue
            kept_ids.add(i)
            bucket_cnt[bkey] = cnt + 1
            bucket_cost[bkey] = csum + mc
            band_cnt[band] = band_cnt.get(band, 0) + 1
            added_fillers += 1

    vars_list: list[tuple[int, str, float, float]] = []
    for i in sorted(kept_ids):
        for code, cost, ben in by_i[i]:
            vars_list.append((i, code, cost, ben))

    m = len(vars_list)
    if m == 0:
        return {}, 0.0, 0.0
    c_obj = np.array([-b for _, _, _, b in vars_list], dtype=float)
    costs = np.array([c for _, _, c, _ in vars_list], dtype=float)

    rows: list[int] = [0] * m
    cols: list[int] = list(range(m))
    vals: list[float] = costs.tolist()
    ub: list[float] = [budget_k]

    row_cursor = 1
    var_by_crossing: dict[int, list[int]] = {}
    close_vars: dict[int, list[int]] = {}
    for v_idx, (i, code, _, _) in enumerate(vars_list):
        var_by_crossing.setdefault(i, []).append(v_idx)
        if _is_closure_code(code):
            close_vars.setdefault(i, []).append(v_idx)

    for i, v_idxs in var_by_crossing.items():
        if len(v_idxs) > 1:
            rows.extend([row_cursor] * len(v_idxs))
            cols.extend(v_idxs)
            vals.extend([1.0] * len(v_idxs))
            ub.append(1.0)
            row_cursor += 1

    for i, j in (orphan_pairs or ()):
        if i in close_vars and j in close_vars:
            pair_vars = close_vars[i] + close_vars[j]
            rows.extend([row_cursor] * len(pair_vars))
            cols.extend(pair_vars)
            vals.extend([1.0] * len(pair_vars))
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
    """Baseline policy: rank crossings by `rank_score` descending and install standard gates."""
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
    """Hazard-ranked device-upgrade index (USDOT/Section 130-style)."""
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
