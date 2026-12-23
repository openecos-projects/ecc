"""Physical QoR record dimensions Q_T, Q_I, Q_A, Q_P, Q_R (spec §8).

Qphys = (Q_T, Q_I, Q_A, Q_P, Q_R) with each coordinate in [0, 100] or
None (explicit UNKNOWN). Physical quality is never conflated with
signoff feasibility: a failing design still reports continuous quality
coordinates while the scalar projection is vetoed to zero elsewhere.
"""

import dataclasses
from math import isfinite, log1p

from chipcompiler.analysis.qor.calibration import (
    CalibrationConfig,
    CalibrationError,
    clamp01,
    psi_cost,
    psi_target,
)
from chipcompiler.analysis.qor.features import FeatureBundle
from chipcompiler.analysis.qor.loader import QorInputs
from chipcompiler.analysis.qor.models import QorDimension


def _quality_state(value):
    """Policy mapping from a continuous [0, 100] quality coordinate."""
    if value is None:
        return "UNKNOWN"
    if value >= 80.0:
        return "PASS"
    if value >= 60.0:
        return "WATCH"
    return "FAIL"


def _dimension(
    key: str, bundle: FeatureBundle, value: float | None, *ids: str, state: str | None = None
) -> QorDimension:
    return QorDimension(
        key, value, state or _quality_state(value), [bundle.features[k] for k in ids]
    )


def _setup_score(ws: float, tns: float | None, period: float, cfg: CalibrationConfig) -> float:
    if ws < 0:
        term = max(0.0, 1 - abs(ws) / (cfg.timing_fail_fraction * period))
        if tns is not None:
            term = 0.7 * term + 0.3 / (1 + log1p(abs(tns) / period))
        return 50 * term
    gb, full = cfg.guardband_fraction * period, cfg.timing_full_fraction * period
    if ws <= gb:
        return 50 + 40 * ws / gb
    return 90 + 10 * clamp01((ws - gb) / (full - gb))


def _timing(bundle: FeatureBundle, inputs: QorInputs) -> QorDimension:
    cfg = inputs.calibration
    ws, tclk = inputs.value("sta_setup_wns"), inputs.tclk_ns
    hold = None if inputs.sta_setup_only else inputs.value("sta_hold_wns")
    value = None
    state = "UNKNOWN"
    if ws is not None and tclk is not None and tclk > 0:
        base = _setup_score(ws, inputs.value("sta_setup_tns"), tclk, cfg)
        if hold is not None:
            q_hold = (
                50 + 50 * clamp01(hold / cfg.hold_guardband_ns)
                if hold >= 0
                else 50 * max(0.0, 1 + hold / cfg.hold_fail_ns)
            )
            base = 0.75 * base + 0.25 * q_hold if min(ws, hold) >= 0 else min(base, q_hold)
        value = base * (1 - (bundle.drv_penalty or 0))
        if ws < 0 or (hold is not None and hold < 0) or value < 60:
            state = "FAIL"
        elif (
            ws < cfg.guardband_fraction * tclk
            or (hold is not None and hold < cfg.hold_guardband_ns)
            or value < 80
        ):
            state = "WATCH"
        elif ws > cfg.over_provision_fraction * tclk:
            state = "OPPORTUNITY"
        else:
            state = "PASS"
    return _dimension(
        "timing",
        bundle,
        value,
        "F_STA_HEADROOM",
        "F_STA_HOLD_HEADROOM",
        "F_STA_DRV_PENALTY",
        state=state,
    )


def _cost(value: float | None, pref: float, fail: float) -> float | None:
    return 100 * psi_cost(value, pref, fail) if value is not None else None


def _weighted(*terms: tuple[float, float | None]) -> float | None:
    available = [(w, q) for w, q in terms if q is not None]
    return sum(w * q for w, q in available) / sum(w for w, _ in available) if available else None


def _interconnect(bundle: FeatureBundle, inputs: QorInputs) -> QorDimension:
    cfg = inputs.calibration
    q_wl = _cost(bundle.i_place, cfg.tau_i_pref, cfg.tau_i_place_fail)
    value = None
    if bundle.post_route:
        routed = bundle.i_total if bundle.i_total is not None else bundle.i_signal
        if routed is not None:
            q_wl = _cost(routed, cfg.tau_i_pref, cfg.tau_i_route_fail)
        if q_wl is not None:
            severity = bundle.congestion_severity
            q_cong = 100 * (1 - clamp01(severity)) if severity is not None else None
            q_via = _cost(bundle.via_per_pin, cfg.tau_via_per_pin_pref, cfg.tau_via_per_pin_fail)
            value = _weighted((0.55, q_wl), (0.30, q_cong), (0.15, q_via))
            dr = inputs.value("route_dr_total_violation_count")
            if value is not None and dr is not None and dr > 0:
                value *= 1 - min(cfg.dr_penalty_cap, 0.20 + 0.15 * log1p(dr))
    elif q_wl is not None:
        value = q_wl * (1 - (bundle.place_congestion_severity or 0))
    return _dimension(
        "interconnect",
        bundle,
        value,
        "F_PL_I_PLACE",
        "F_RT_I_ROUTE",
        "F_RT_I_TOTAL",
        "F_PL_CONG_CONC",
        "F_RT_VIA_DENSITY",
        "F_RCX_CPL_FRAC",
        "F_PL_CORE_EGR_OVERFLOW_FRAC",
        "F_RT_I_SIGNAL",
        "F_RT_VIA_PER_PIN",
        "F_RT_LA_OVERFLOW",
        "F_RT_DR_VIOLATIONS",
    )


def _area(bundle: FeatureBundle, inputs: QorInputs) -> QorDimension:
    cfg = inputs.calibration
    priors = getattr(inputs, "priors", None)
    util = bundle.std_cell_utilization
    if util is None:
        util = inputs.value("core_utilization")
    value = None
    if util is not None:
        minimum = cfg.tau_area_min_pad_limited if bundle.pad_limited else cfg.tau_area_min
        synth_cells = inputs.value("synthesis_cell_count")
        growth_pref = cfg.tau_area_growth_pref
        growth_fail = cfg.tau_area_growth_fail
        if synth_cells is not None and synth_cells < 1000:
            growth_pref = max(growth_pref, 1.35)
            growth_fail = max(growth_fail, 1.85)
        mpc66_max_cells = getattr(priors, "mpc66_max_cells", 2000)
        mpc66_max_util = getattr(priors, "mpc66_max_recommended_core_util", 0.25)
        core_util_metric = inputs.value("core_utilization")
        if (
            getattr(inputs, "is_mpc66", False)
            and synth_cells is not None
            and synth_cells < mpc66_max_cells
            and (
                bundle.pad_limited
                or util <= mpc66_max_util
                or (core_util_metric is not None and core_util_metric <= mpc66_max_util)
            )
        ):
            minimum = min(minimum, 0.12)
        value = 100 * psi_target(util, minimum, cfg.tau_area_max, cfg.tau_area_hard_max)
        growth = _cost(bundle.area_growth, growth_pref, growth_fail)
        if growth is not None:
            value = 0.60 * value + 0.40 * growth
    return _dimension(
        "area", bundle, value, "F_PLAN_DENSITY", "F_AREA_STD_UTIL", "F_AREA_BACKEND_GROWTH"
    )


def _power(bundle: FeatureBundle, inputs: QorInputs) -> QorDimension:
    cfg = inputs.calibration
    budget, total = inputs.power_budget_uw, inputs.power_total_uw
    value = None
    if budget is not None and budget > 0 and total is not None:
        u = total / budget
        if u <= 1:
            value = cfg.power_budget_score + (100 - cfg.power_budget_score) * psi_cost(
                u, cfg.power_pref_ratio, 1.0
            )
        else:
            value = cfg.power_budget_score * psi_cost(u, 1.0, cfg.power_fail_ratio)
    return _dimension("power", bundle, value, "F_PWR_LEAK_FRAC")


def _robustness(bundle: FeatureBundle, inputs: QorInputs) -> QorDimension:
    cfg = inputs.calibration
    low, high = inputs.value("clock_path_min_buffer"), inputs.value("clock_path_max_buffer")
    cts = _cost(bundle.clock_skew_ratio, cfg.tau_skew_pref, cfg.tau_skew_fail)
    if high is not None and low is not None:
        if low > high:
            cts = None
        elif cts is None and high >= 1:
            cts = 100 * (1 - clamp01((high - low - 1) / max(4.0, high)))
    setup = _cost(bundle.pvt_setup_spread, cfg.tau_pvt_setup_pref, cfg.tau_pvt_setup_fail)
    if setup is None and bundle.pvt_setup_disp is not None:
        setup = 100 * (1 - clamp01(bundle.pvt_setup_disp))
    hold = _cost(bundle.pvt_hold_spread_ns, cfg.tau_pvt_hold_pref_ns, cfg.tau_pvt_hold_fail_ns)
    pvt = _weighted((1.0, setup), (1.0, hold))
    emir_synthetic = bool(inputs.emir and getattr(inputs.emir, "is_synthetic", False))
    ir = (
        None
        if emir_synthetic
        else _cost(bundle.emir_ir_drop_pct, cfg.tau_ir_drop_pref, cfg.tau_ir_drop_fail)
    )
    if ir is not None and bundle.emir_em_violations:
        ir *= 1 - min(0.50, 0.15 * log1p(bundle.emir_em_violations))
    si = _cost(bundle.features["F_RCX_CPL_FRAC"].value, cfg.tau_si_cpl_pref, cfg.tau_si_cpl_fail)
    value = _weighted((0.30, cts), (0.30, pvt), (0.25, ir), (0.15, si))
    return _dimension(
        "robustness",
        bundle,
        value,
        "F_CTS_BUF_IMBAL",
        "F_STA_PVT_SETUP_DISP",
        "F_STA_PVT_HOLD_DISP",
        "F_STA_PVT_MAX_DISP",
        "F_CTS_SKEW_RATIO",
        "F_STA_PVT_SETUP_SPREAD",
        "F_STA_PVT_HOLD_SPREAD",
        "F_EMIR_IR_DROP_PCT",
        "F_EMIR_VDD_WORST_DROP_PCT",
        "F_EMIR_VSS_WORST_BOUNCE_PCT",
        "F_EMIR_EM_VIOLATIONS",
        "F_RCX_CPL_FRAC",
    )


def _clamp_score(value: float) -> float:
    return max(0.0, min(100.0, value))


def evaluate_dimensions(bundle, inputs) -> dict:
    dimensions = {}
    for key, builder in (
        ("timing", _timing),
        ("interconnect", _interconnect),
        ("area", _area),
        ("power", _power),
        ("robustness", _robustness),
    ):
        try:
            dimension = builder(bundle, inputs)
        except CalibrationError:
            # Contain a bad calibration input to its own dimension (UNKNOWN)
            # so one dimension cannot abort the whole QoR report.
            dimension = QorDimension(key=key, value=None, state="UNKNOWN", features=[])
        if dimension.value is not None:
            if not isfinite(dimension.value):
                dimension = QorDimension(
                    key=key,
                    value=None,
                    state="UNKNOWN",
                    features=dimension.features,
                )
            elif not 0.0 <= dimension.value <= 100.0:
                dimension = dataclasses.replace(dimension, value=_clamp_score(dimension.value))
        dimensions[dimension.key] = dimension
    return dimensions
