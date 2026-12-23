"""Shared classification of physical root causes for the V5 QoR report."""

from chipcompiler.analysis.qor.context import DEFAULT_HOLD_MARGIN
from chipcompiler.analysis.qor.models import CriticalPathAnatomy
from chipcompiler.analysis.qor.priors import PriorsOverlay

_INCOMPLETE_STATES = frozenset({"Incomplete", "Failed", "Error"})
_PNR_FLOW_STEPS = (
    "pre_floorplan",
    "post_floorplan",
    "placement",
    "cts",
    "legalization",
    "timing_optimization",
    "routing",
)


def current_std_ut(inputs, bundle) -> float | None:
    """Best available standard-cell utilization reading."""
    val = inputs.value("effective_std_cell_utilization")
    if val is not None:
        return val
    traj = getattr(inputs, "stage_trajectory", None)
    if traj is not None:
        for point in reversed(traj.points):
            if point.std_ut is not None:
                return point.std_ut
    if bundle.std_cell_utilization is not None:
        return bundle.std_cell_utilization
    return inputs.value("core_utilization")


def tdrc_total(inputs) -> int:
    total = 0
    for key in (
        "sta_max_transition_violation_count",
        "sta_max_capacitance_violation_count",
        "sta_max_fanout_violation_count",
    ):
        val = inputs.value(key)
        if val is not None and val > 0:
            total += int(round(val))
    return total


def classify_setup_root_cause(
    inputs,
    bundle,
    anatomy: CriticalPathAnatomy | None = None,
) -> str:
    """Identify setup hypotheses from the measured path and routing evidence."""
    std_ut = current_std_ut(inputs, bundle)
    drc = inputs.value("drc_count") or 0
    routed_inf = bundle.i_total if bundle.i_total is not None else bundle.i_signal
    setup_wns = inputs.value("sta_setup_wns")
    hold_wns = inputs.value("sta_hold_wns")
    hold_margin = getattr(inputs, "current_hold_margin", DEFAULT_HOLD_MARGIN)
    tdrc = tdrc_total(inputs)
    drv_penalty = bundle.drv_penalty or 0.0
    path_anatomy = (
        anatomy if anatomy is not None else getattr(inputs, "critical_path_anatomy", None)
    )

    if path_anatomy is not None and path_anatomy.bottleneck_class == "io_constrained":
        return "setup.io_constraints"

    if (
        (
            not bundle.post_route
            and inputs.step_state("routing") != "Success"
            and std_ut is not None
            and std_ut >= 0.85
        )
        or drc > 0
        or (routed_inf is not None and routed_inf > 1.55)
    ):
        return "setup.caused_by_congestion"

    if (
        setup_wns is not None
        and -0.5 <= setup_wns < 0.0
        and hold_wns is not None
        and hold_wns >= 0.08
        and hold_margin >= 0.08
    ):
        return "setup.caused_by_hold_bloat"

    if tdrc > 50 or drv_penalty >= 0.12:
        return "setup.caused_by_drv_slew"

    if (
        path_anatomy is not None
        and path_anatomy.bottleneck_class == "logic_dominated"
        and (std_ut is None or std_ut < 0.78)
        and drc == 0
    ):
        return "setup.rtl_logic_depth_bound"

    return "setup.timing_shortfall"


def detect_p0_area_failure(inputs, bundle) -> tuple[str, str] | None:
    """Return ``(root_cause_code, failed_step)`` when an early PNR step failed."""
    priors = getattr(inputs, "priors", None) or PriorsOverlay()
    failed_pnr = next(
        (step for step in _PNR_FLOW_STEPS if inputs.step_state(step) in _INCOMPLETE_STATES),
        None,
    )
    if failed_pnr is None:
        return None
    synth_cells = inputs.value("synthesis_cell_count")
    if (
        getattr(inputs, "is_mpc66", False)
        and synth_cells is not None
        and synth_cells < priors.mpc66_max_cells
    ):
        return "area.mpc66_io_overhead", failed_pnr
    return "area.infeasible", failed_pnr
