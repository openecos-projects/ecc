"""Placement and effective routed congestion using core-normalized overflow."""

from chipcompiler.analysis.qor.calibration import TAU_RUDY_FAIL, clamp01
from chipcompiler.analysis.qor.loader import QorInputs


def congestion_severity(
    inputs: QorInputs, *, post_route: bool
) -> tuple[float | None, float | None, float | None]:
    cfg = inputs.calibration
    core = inputs.core_egr
    cells = core.core_gcells if core else inputs.egr_gcell_count
    overflowed = core.core_overflowed_gcells if core else inputs.egr_overflowed_gcell_count
    fraction = overflowed / cells if overflowed is not None and cells and cells > 0 else None
    total = (
        core.core_overflow_total if core else inputs.value("place_congestion_egr_overflow_total")
    )
    peak = core.core_overflow_max if core else inputs.value("place_congestion_egr_overflow_max")
    terms = []
    if fraction is not None:
        terms.append(clamp01(fraction / cfg.tau_cong_frac_fail))
    if total is not None:
        scale = max(cfg.tau_cong_vol_floor, cfg.tau_cong_vol_per_gcell * cells) if cells else 100.0
        terms.append(clamp01(total / scale))
    if peak is not None:
        terms.append(0.6 * clamp01((peak - cfg.tau_egr_peak_knee) / cfg.tau_egr_peak_span))
    rudy = inputs.value("place_rudy_utilization_max")
    if rudy is not None:
        terms.append(clamp01(rudy / TAU_RUDY_FAIL))
    place = max(terms, default=None)
    la = inputs.value("route_la_total_overflow")
    dr = inputs.value("route_dr_total_violation_count")
    effective = place
    if post_route and la is not None:
        scale = max(cfg.tau_la_floor, cfg.tau_la_per_gcell * cells) if cells else 100.0
        history = 0.5 * (place or 0)
        if la == 0 and not dr:
            history = min(
                cfg.hist_egr_cap_clean_route, cfg.hist_egr_scale_clean_route * (place or 0)
            )
        effective = max(clamp01(la / scale), history)
    elif post_route and dr == 0 and place is not None:
        effective = min(cfg.hist_egr_cap_clean_route, cfg.hist_egr_scale_clean_route * (place or 0))
    return fraction, place, effective
