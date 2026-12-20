from typing import Protocol

from chipcompiler.data.step.failure_types import Cause

from . import physical
from .context import StepDiagnosticContext
from .patterns import Pattern, diagnosed
from .signoff import signoff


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


_cts_errors = _patterns(*physical.CTS)

RULES: dict[str, StepDiagnosticRule] = {
    "synthesis": _patterns(*physical.SYNTHESIS),
    "pre_floorplan": _patterns(*physical.FLOORPLAN),
    "macro_placement": _patterns(*physical.MACRO_PLACEMENT, *physical.FLOORPLAN),
    "post_floorplan": _patterns(*physical.POST, *physical.FLOORPLAN),
    "preplace": _patterns(*physical.UTILIZATION_OVERFLOW, *physical.SIZER),
    "timing_optimization": _patterns(*physical.UTILIZATION_OVERFLOW, *physical.SIZER),
    "placement": _patterns(*physical.UTILIZATION_OVERFLOW, *physical.PLACEMENT),
    "diff_sizing": _patterns(*physical.UTILIZATION_OVERFLOW, *physical.PLACEMENT),
    "legalization": _patterns(*physical.UTILIZATION_OVERFLOW, *physical.LEGAL),
    "cts": _cts,
    "routing": _patterns(*physical.ROUTING),
    "filler": _patterns(*physical.FILLER),
    **dict.fromkeys(("drc", "lvs", "sta", "rcx", "harden"), signoff),
}


def recognize(context: StepDiagnosticContext) -> Cause | None:
    rule = RULES.get(context.step_name)
    return rule(context.step_name, context) if rule else None
