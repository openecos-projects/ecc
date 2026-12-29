"""Shared classification of physical root causes for the V5 QoR report."""

from decimal import Decimal

from chipcompiler.analysis.qor.context import DEFAULT_HOLD_MARGIN
from chipcompiler.analysis.qor.models import CriticalPathAnatomy
from chipcompiler.analysis.qor.physical import measured_la
from chipcompiler.analysis.qor.priors import PriorsOverlay
from chipcompiler.data.types import SkippableStepEnum, StateEnum, StepEnum
from chipcompiler.utility.json import JsonObject, finite_number

_INCOMPLETE_STATES = frozenset({StateEnum.Imcomplete, StateEnum.Invalid, "Failed", "Error"})
# Include both current 3-stage ecc-placeopt PNR steps and retired legacy PNR
# steps so historical workspaces retain accurate pre-filler density readings.
PNR_FLOW_STEPS: tuple[str, ...] = (
    StepEnum.PRE_FLOORPLAN.value,
    StepEnum.MACRO_PLACEMENT.value,
    StepEnum.POST_FLOORPLAN.value,
    StepEnum.PREPLACE.value,
    StepEnum.PLACEMENT.value,
    SkippableStepEnum.DIFF_OPT.value,
    StepEnum.DIFF_SIZING.value,
    StepEnum.CTS.value,
    StepEnum.LEGALIZATION.value,
    SkippableStepEnum.TIMING_OPT.value,
    StepEnum.ROUTING.value,
)


# Explicit trial policy. This leaves catalog ranges and user settings untouched.
_UTIL_STEP = Decimal("0.05")
_MIN_UTIL = Decimal("0.40")


def valid_utilization_target(target: object) -> bool:
    """Bound project-backed trials as well as congestion-driven adjustments."""
    value = finite_number(target)
    return value is not None and _MIN_UTIL <= Decimal(str(value)) <= 1


def next_core_util(current: object) -> float | None:
    """Allow one full decrement from the actual target, never clamp or reset it."""
    value = finite_number(current)
    if value is None or not 0 < value <= 1:
        return None
    target = Decimal(str(value)) - _UTIL_STEP
    return float(target) if target >= _MIN_UTIL else None


def verified_route_overflow(payload: object, cached: object) -> int | float | None:
    """Cross-check the cached LA result without interpreting early or DR counters as LA."""
    data = JsonObject(payload)
    route = data.get("routing")
    if (
        not isinstance(route, dict)
        or data.get("step", "routing") != "routing"
        or ("run" in data and data.get_obj("run").get("state") != StateEnum.Success)
    ):
        return None
    try:
        measured = finite_number(measured_la(route).get("total_overflow"))
    except OverflowError:
        return None
    if measured is None or measured < 0 or measured != finite_number(cached):
        return None
    return measured


def _congestion(route_la_total_overflow: object, drc_count: object) -> bool:
    overflow = finite_number(route_la_total_overflow)
    failures = finite_number(drc_count)
    return (
        overflow is not None
        and overflow > 0
        and failures is not None
        and failures > 1
        and int(failures) == failures
    )


def congestion_core_util(
    current: object,
    *,
    route_la_total_overflow: object,
    drc_count: object,
    fixed_outline: bool | None,
) -> float | None:
    """Use only verified routing LA overflow and an independent final DRC total."""
    if fixed_outline is not False or not _congestion(route_la_total_overflow, drc_count):
        return None
    return next_core_util(current)


def routed_congestion(inputs) -> bool:
    """An early overflow or a router's own violation count cannot confirm a final DRC."""
    la = inputs.metrics.get("route_la_total_overflow")
    drc = inputs.metrics.get("drc_count")
    return (
        inputs.verified_congestion_counts
        and la is not None
        and la.step == "routing"
        and la.scope in (None, "project", "routing", "final_route")
        and inputs.step_state(la.step) == StateEnum.Success
        and drc is not None
        and drc.step == "drc"
        and drc.scope in (None, "project", "drc", "final_drc")
        and inputs.step_state(drc.step) == StateEnum.Success
        and _congestion(la.value, drc.value)
    )


def density_measurement(step: str, scope: object, unit: object, value: object) -> float | None:
    """A signoff or filler sample is not the pre-filler utilization of a PNR stage."""
    alias = {"routing": "final_route", "post_floorplan": "floorplan"}.get(step)
    if (
        step not in PNR_FLOW_STEPS
        or scope not in (None, "", "project", step, alias)
        or unit not in (None, "", "ratio")
    ):
        return None
    measured = finite_number(value)
    return measured if measured is not None and measured >= 0 else None


def current_std_ut(inputs, bundle=None, *, trajectory=None) -> float | None:
    """Read the latest measured pre-filler density once, after any sizing pass."""
    traj = getattr(inputs, "stage_trajectory", None) or trajectory
    if traj is not None:
        for point in reversed(traj.points):
            if inputs is not None and inputs.step_state(point.step) != StateEnum.Success:
                continue
            measured = density_measurement(point.step, None, None, point.std_ut)
            if measured is not None:
                return measured
    # Standalone analyzers can supply a typed record without loading a stage
    # trajectory. Do not resurrect a rejected step payload from the global cache.
    if inputs is not None and not inputs.analyzed_steps:
        record = inputs.metrics.get("effective_std_cell_utilization")
        if record is not None and inputs.step_state(record.step) == StateEnum.Success:
            value = density_measurement(record.step, record.scope, record.unit, record.value)
            if value is not None:
                return value
    return bundle.std_cell_utilization if bundle is not None else None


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


def effective_hold_margin(inputs) -> int | float | None:
    """Use the resolved knob when available. An invalid value stays unknown."""
    legacy = getattr(inputs, "current_hold_margin", DEFAULT_HOLD_MARGIN)
    return finite_number(
        getattr(inputs, "current_params", {}).get("timing_opt.hold_margin", legacy)
    )


def classify_setup_root_cause(
    inputs,
    bundle,
    anatomy: CriticalPathAnatomy | None = None,
) -> str:
    """Identify setup hypotheses from the measured path and routing evidence."""
    std_ut = current_std_ut(inputs, bundle)
    drc = inputs.value("drc_count")
    setup_wns = inputs.value("sta_setup_wns")
    hold_wns = inputs.value("sta_hold_wns")
    hold_margin = effective_hold_margin(inputs)
    tdrc = tdrc_total(inputs)
    drv_penalty = bundle.drv_penalty or 0.0
    path_anatomy = (
        anatomy if anatomy is not None else getattr(inputs, "critical_path_anatomy", None)
    )

    if path_anatomy is not None and path_anatomy.bottleneck_class == "io_constrained":
        return "setup.io_constraints"

    if routed_congestion(inputs):
        return "setup.caused_by_congestion"

    if (
        setup_wns is not None
        and -0.5 <= setup_wns < 0.0
        and hold_wns is not None
        and hold_wns >= 0.08
        and inputs.value("sta_hold_violation_count") == 0
        and hold_margin is not None
        and hold_margin >= 0.08
        and inputs.step_state("timing_optimization") == StateEnum.Success
        and "timing_optimization" not in inputs.skipped_steps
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
        (step for step in PNR_FLOW_STEPS if inputs.step_state(step) in _INCOMPLETE_STATES),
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
    return "flow.pnr_incomplete", failed_pnr
