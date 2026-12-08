"""TypedDict contracts for persisted `mart.model_run.metrics` JSONB payloads.

These schemas document the exact cross-language contract between Python writers
(`allocator.py`, `feasibility.py`) and Quarto/R consumers (`site/pages/capital-allocation.qmd`,
`site/pages/research.qmd`, `cli_reports.py`).
"""
from __future__ import annotations

from typing import TypedDict


class FrontierRow(TypedDict):
    budget_m: int
    mip_prevented: float
    mip_p05: float
    mip_p95: float
    mip_crossings: int
    mip_spent_m: float
    noc_prevented: float
    noc_p05: float
    noc_p95: float
    noc_crossings: int
    greedy_prevented: float
    mip_vs_greedy_gap_pct: float
    section130_prevented: float
    section130_p05: float
    section130_p95: float
    section130_crossings: int
    exposure_gates_prevented: float
    exposure_p05: float
    exposure_p95: float
    exposure_gates_crossings: int
    mip_gain_vs_sec130_pct: float
    noc_gain_vs_sec130_pct: float
    bt_mip: float
    bt_mip_p05: float
    bt_mip_p95: float
    bt_noc: float
    bt_noc_p05: float
    bt_noc_p95: float
    bt_sec130: float
    bt_sec130_p05: float
    bt_sec130_p95: float
    bt_exp: float
    bt_exp_p05: float
    bt_exp_p95: float
    bt_mip_gain_vs_sec130_pct: float
    bt_noc_gain_vs_sec130_pct: float
    bt_boot_mip_lo: float
    bt_boot_mip_hi: float
    bt_boot_noc_lo: float
    bt_boot_noc_hi: float


class AllocatorRunMetrics(TypedDict):
    """mart.model_run (model_family='crossing_allocator', variant='mckp_eb_v1')."""
    source_crossing_run_id: int
    data_as_of: str
    n_crossings: int
    n_options: int
    closure_eligible_crossings: int
    orphan_closure_pairs: int
    horizon_years: int
    discount_rate: float
    pv_factor: float
    treatments: list[dict]
    calibration: dict
    frontier: list[FrontierRow]
    treatment_mix: list[dict]
    state_summary: list[dict]
    device_summary: list[dict]
    diversion_summary: dict
    discount_sensitivity: dict
    stability: dict


class RollingBacktestMetrics(TypedDict):
    """mart.model_run (model_family='crossing_allocator', variant='rolling_backtest_v1')."""
    data_as_of: str
    origins: list[dict]
    pooled_16yr: dict
    long_10yr: dict


class ClosureFeasibilityMetrics(TypedDict):
    """mart.model_run (model_family='crossing_allocator', variant='closure_feasibility_v1')."""
    source_crossing_run_id: int
    data_as_of: str
    budget_m: int
    train_window: str
    test_window: str
    n_train: int
    closed_train: int
    train_close_rate_pct: float
    pre22_4yr_close_rate_pct: float
    half_pre22_4yr_close_rate_pct: float
    n_test: int
    closed_test: int
    test_close_rate_pct: float
    n_closure_eligible: int
    elig_test_closed: int
    elig_test_close_rate_pct: float
    auc_train: float
    auc_test_all: float
    auc_test_eligible: float
    public_vs_private: list[dict]
    odds_ratios: list[dict]
    quintiles_all: list[dict]
    quintiles_eligible: list[dict]
    bt_haz_baseline: float
    bt_haz_usd_speed_m: float
    pareto_curve: list[dict]
    weighted_models: list[dict]
    severity_objective_variant: dict
    valuation: dict
    state_gap_summary: list[dict]
    policy_gap: dict
