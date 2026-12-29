"""Calibration functions and default threshold constants (spec §3.2, §8).

Two mathematical classes exist and are never interchanged:

* ``psi_cost`` — one-sided monotone non-increasing cost calibration for
  lower-is-better quantities that have a preferred plateau (interconnect
  inflation, power budget consumption, timing violation scale). Values at
  or below the preferred threshold receive full credit; approaching the
  geometric lower bound is never penalized.
* ``psi_target`` — two-sided target-interval calibration for parameters
  where both under- and over-allocation are sub-optimal (placed core
  utilization). ``tau_min > 0`` keeps the under-allocation branch
  well-defined, so metrics whose preferred lower bound is zero-adjacent
  (inflation >= 1.0) must use ``psi_cost`` instead.

Default thresholds are CALIBRATED_HEURISTIC values from the spec. They
are engineering defaults, not physical laws; every consumer must present
them as calibrated policy.
"""

from dataclasses import dataclass, replace
from math import isfinite


class CalibrationError(ValueError):
    """Raised when calibration parameters violate their ordering contract."""


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def psi_cost(value: float, tau_pref: float, tau_fail: float) -> float:
    """One-sided monotone cost calibration (spec eq. 10)."""
    if not (_finite(tau_pref) and _finite(tau_fail)) or not tau_pref < tau_fail:
        raise CalibrationError(f"require tau_pref < tau_fail, got {tau_pref!r}, {tau_fail!r}")
    if not _finite(value):
        raise CalibrationError(f"non-finite calibration input: {value!r}")
    if value <= tau_pref:
        return 1.0
    if value >= tau_fail:
        return 0.0
    return (tau_fail - value) / (tau_fail - tau_pref)


def psi_target(value: float, tau_min: float, tau_max: float, tau_fail: float) -> float:
    """Two-sided target-interval calibration (spec eq. 11)."""
    if not (_finite(tau_min) and _finite(tau_max) and _finite(tau_fail)):
        raise CalibrationError("target-interval thresholds must be finite numbers")
    if not 0 < tau_min <= tau_max < tau_fail:
        raise CalibrationError(
            f"require 0 < tau_min <= tau_max < tau_fail, got {tau_min!r}, {tau_max!r}, {tau_fail!r}"
        )
    if not _finite(value):
        raise CalibrationError(f"non-finite calibration input: {value!r}")
    if tau_min <= value <= tau_max:
        return 1.0
    if value < tau_min:
        return max(0.0, value / tau_min)
    return max(0.0, min(1.0, (tau_fail - value) / (tau_fail - tau_max)))


def clamp01(value: float) -> float:
    if not _finite(value):
        raise CalibrationError(f"non-finite clamp input: {value!r}")
    return max(0.0, min(1.0, value))


def suggested_frequency_mhz(
    target_period_ns: float, setup_wns_ns: float, guard_fraction: float
) -> float | None:
    """Suggested clock frequency (MHz) when the target sits outside its guard band.

    The configured target is acceptable while setup slack stays inside
    ``[0, guard_fraction * target_period_ns]``: positive slack up to the guard
    is normal provisioning, negative slack means the target is missed.
    Outside the band, ``target_period - setup_wns + guard`` re-opens exactly
    the guard as headroom at the retargeted period — slower when setup fails,
    faster when the margin is excess. Inputs that cannot describe a period
    yield None, so "no suggestion" is the answer inside the band.
    """
    if not (_finite(target_period_ns) and _finite(setup_wns_ns)):
        return None
    if target_period_ns <= 0:
        return None
    guard_ns = guard_fraction * target_period_ns
    if not _finite(guard_ns):
        return None
    if 0 <= setup_wns_ns <= guard_ns:
        return None
    suggested_period_ns = target_period_ns - setup_wns_ns + guard_ns
    if suggested_period_ns <= 0:
        return None
    return 1000.0 / suggested_period_ns


@dataclass(frozen=True)
class CalibrationConfig:
    guardband_fraction: float = 0.05
    timing_full_fraction: float = 0.10
    timing_fail_fraction: float = 0.20
    over_provision_fraction: float = 0.20
    hold_guardband_ns: float = 0.03
    hold_fail_ns: float = 0.20
    drv_penalty_cap: float = 0.30
    tau_i_pref: float = 1.25
    tau_i_place_fail: float = 1.75
    tau_i_route_fail: float = 1.85
    tau_cong_frac_fail: float = 0.02
    tau_cong_vol_per_gcell: float = 0.03
    tau_cong_vol_floor: float = 50.0
    tau_egr_peak_knee: float = 2.0
    tau_egr_peak_span: float = 20.0
    tau_la_per_gcell: float = 0.02
    tau_la_floor: float = 50.0
    tau_via_per_pin_pref: float = 2.5
    tau_via_per_pin_fail: float = 5.0
    hist_egr_cap_clean_route: float = 0.15
    hist_egr_scale_clean_route: float = 0.35
    dr_penalty_cap: float = 0.80
    tau_area_min: float = 0.45
    tau_area_min_pad_limited: float = 0.30
    tau_area_max: float = 0.78
    tau_area_hard_max: float = 0.90
    tau_area_growth_pref: float = 1.20
    tau_area_growth_fail: float = 1.60
    power_pref_ratio: float = 0.70
    power_budget_score: float = 60.0
    power_fail_ratio: float = 1.30
    tau_skew_pref: float = 0.05
    tau_skew_fail: float = 0.12
    tau_pvt_setup_pref: float = 0.50
    tau_pvt_setup_fail: float = 0.85
    tau_pvt_hold_pref_ns: float = 0.20
    tau_pvt_hold_fail_ns: float = 0.50
    tau_ir_drop_pref: float = 0.02
    tau_ir_drop_fail: float = 0.10
    tau_si_cpl_pref: float = 0.45
    tau_si_cpl_fail: float = 0.75


CALIBRATION_PRESETS = {
    "default": CalibrationConfig(),
    "ics55_9t": CalibrationConfig(
        hold_guardband_ns=0.03,
        tau_area_max=0.78,
        tau_area_hard_max=0.90,
        tau_area_growth_pref=1.20,
        tau_area_growth_fail=1.60,
        tau_skew_pref=0.05,
        tau_skew_fail=0.12,
        tau_pvt_hold_pref_ns=0.20,
        tau_pvt_hold_fail_ns=0.50,
    ),
    "aggressive": CalibrationConfig(
        guardband_fraction=0.08,
        timing_full_fraction=0.15,
        tau_i_pref=1.20,
        tau_i_route_fail=1.70,
        tau_cong_frac_fail=0.01,
        tau_area_max=0.70,
        tau_area_hard_max=0.90,
        tau_area_growth_pref=1.10,
        tau_area_growth_fail=1.50,
        tau_ir_drop_pref=0.015,
        tau_ir_drop_fail=0.06,
        tau_skew_pref=0.015,
        tau_skew_fail=0.08,
    ),
    "conservative": CalibrationConfig(
        guardband_fraction=0.03,
        timing_full_fraction=0.08,
        tau_i_pref=1.30,
        tau_i_route_fail=2.0,
        tau_cong_frac_fail=0.04,
        tau_area_min=0.35,
        tau_area_max=0.80,
        tau_area_hard_max=0.98,
        tau_ir_drop_pref=0.03,
        tau_ir_drop_fail=0.12,
        tau_skew_pref=0.03,
        tau_skew_fail=0.12,
    ),
}


def apply_priors_to_calibration(cfg: CalibrationConfig, priors) -> CalibrationConfig:
    """Apply an active empirical priors overlay onto area calibration thresholds."""
    if priors is None or not getattr(priors, "active", False):
        return cfg
    hard_max = max(0.84, min(0.96, float(priors.cliff_std_ut)))
    area_max = min(cfg.tau_area_max, round(hard_max - 0.02, 4))
    area_max = max(area_max, cfg.tau_area_min)
    growth_pref = max(float(priors.base_growth_factor), 1.15)
    growth_fail = max(cfg.tau_area_growth_fail, round(growth_pref + 0.30, 4))
    return replace(
        cfg,
        tau_area_max=area_max,
        tau_area_hard_max=hard_max,
        tau_area_growth_pref=growth_pref,
        tau_area_growth_fail=growth_fail,
    )


def resolve_calibration(preset_name: str | None) -> tuple[str, CalibrationConfig, str | None]:
    if preset_name is None:
        preset_name = "default"
    if isinstance(preset_name, str) and preset_name in CALIBRATION_PRESETS:
        return preset_name, CALIBRATION_PRESETS[preset_name], None
    return (
        "default",
        CALIBRATION_PRESETS["default"],
        f"unknown calibration preset {preset_name!r}; using 'default'",
    )


# --- Default calibration constants (spec §8) ---------------------------------

# Interconnect inflation (I_total, and I_place under the D-C ladder).
TAU_I_PREF = CALIBRATION_PRESETS["default"].tau_i_pref
TAU_I_FAIL = CALIBRATION_PRESETS["default"].tau_i_place_fail

# Placed core utilization target interval and physical upper bound.
TAU_AREA_MIN = CALIBRATION_PRESETS["default"].tau_area_min
TAU_AREA_MAX = CALIBRATION_PRESETS["default"].tau_area_max
TAU_AREA_HARD_MAX = CALIBRATION_PRESETS["default"].tau_area_hard_max

# Robustness: structural clock imbalance vs multi-corner PVT dispersion.
W_CTS_IMBALANCE = 0.5
W_PVT_DISPERSION = 0.5

# Congestion severity normalization (spec eq. 21).
TAU_RUDY_FAIL = 1.0
TAU_EGR_MAX_FAIL = 20.0
TAU_EGR_TOTAL_FAIL = 100.0

# Timing fractions of Tclk (USER_PROJECT_CONSTRAINT / CALIBRATED_HEURISTIC).
GUARDBAND_FRACTION = CALIBRATION_PRESETS["default"].guardband_fraction
TIMING_FAIL_FRACTION = CALIBRATION_PRESETS["default"].timing_fail_fraction
OVER_PROVISION_FRACTION = CALIBRATION_PRESETS["default"].over_provision_fraction

# Signoff-gate severity normalization references (spec eq. 52-54).
TAU_DRC_REF = 100.0
TAU_LVS_REF = 50.0
HARDEN_DELIVERABLE_COUNT = 3  # GDS, LEF, LIB

# Feature watch levels for robustness contributors (POLICY threshold):
# a contributor consuming less than 10% of its dimension budget is clean.
ROBUSTNESS_CONTRIBUTOR_WATCH = 0.10
