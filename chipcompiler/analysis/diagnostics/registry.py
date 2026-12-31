from typing import Protocol

from chipcompiler.data.step.failure_types import Cause
from chipcompiler.data.types import StepEnum

from . import physical
from .context import StepDiagnosticContext
from .patterns import Pattern, diagnosed
from .signoff import signoff
from .utilization import overflow_cause


class StepDiagnosticRule(Protocol):
    def __call__(self, step_name: str, context: StepDiagnosticContext, /) -> Cause | None: ...


def _patterns(*rules: Pattern) -> StepDiagnosticRule:
    def recognize(step: str, context: StepDiagnosticContext) -> Cause | None:
        for rule in rules:
            if context.no_clock and rule.code == "cts.clock_unbound_or_no_sinks":
                continue
            if cause := rule.match(context):
                return cause
        return None

    return recognize


def _cts(step: str, context: StepDiagnosticContext) -> Cause | None:
    sinks = context.qor_metrics.get("clock_sinks", {}).get(
        "value", context.feature_data.get("clock_sinks")
    )
    if not context.no_clock and type(sinks) in (int, float) and sinks == 0:
        return diagnosed("cts.clock_unbound_or_no_sinks", step, {"clock_sinks": 0})
    return _cts_errors(step, context)


_cts_errors = _patterns(*physical.CTS, *physical.LEGAL, *physical.PLACEOPT)

RULES: dict[str, StepDiagnosticRule] = {
    "synthesis": _patterns(*physical.SYNTHESIS),
    "pre_floorplan": _patterns(*physical.FLOORPLAN),
    StepEnum.MACRO_PLACEMENT: _patterns(
        *physical.MACRO_PLACEMENT, *physical.FLOORPLAN, *physical.PLACEOPT
    ),
    "post_floorplan": _patterns(*physical.POST, *physical.FLOORPLAN),
    StepEnum.PLACEMENT: _patterns(*physical.PLACEMENT, *physical.LEGAL, *physical.PLACEOPT),
    StepEnum.CTS: _cts,
    StepEnum.ROUTING: _patterns(*physical.ROUTING, *physical.LEGAL, *physical.PLACEOPT),
    # Read historical evidence under its original step name.
    "preplace": _patterns(*physical.SIZER),
    "timing_optimization": _patterns(*physical.SIZER),
    "diff_opt": _patterns(*physical.PLACEMENT),
    "diff_sizing": _patterns(*physical.PLACEMENT),
    "legalization": _patterns(*physical.LEGAL),
    "filler": _patterns(*physical.FILLER),
    **dict.fromkeys(("drc", "lvs", "sta", "rcx", "harden"), signoff),
}


def recognize(context: StepDiagnosticContext) -> Cause | None:
    if cause := overflow_cause(context.step_name, context.terminal_text(), context.workspace_dir):
        return cause
    rule = RULES.get(context.step_name)
    return rule(context.step_name, context) if rule else None
