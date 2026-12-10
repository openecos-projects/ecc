"""Warnings that qualify a successful tool result."""

import re

from chipcompiler.data.step.notices import StepNotice
from chipcompiler.utility.json import finite_number

from .rules.context import StepDiagnosticContext


def degradation(context: StepDiagnosticContext) -> list[StepNotice]:
    feature = context.feature_data

    def number(key: str) -> float | None:
        value = context.qor_metrics.get(key, {}).get("value", feature.get(key))
        return finite_number(value)

    def matches(pattern: str) -> bool:
        return any(re.search(pattern, line, re.I) for line in context.lines)

    def reported(key: str, pattern: str, *, zero: bool = False) -> bool:
        value = number(key)
        if value is None:
            return matches(pattern)
        return value == 0 if zero else value > 0

    code = message = ""
    match context.step_name:
        case "cts" if not context.no_clock:
            if reported("clock_sinks", r"\b0 clock sinks\b|clock sinks\s*[:=]\s*0\b", zero=True):
                code, message = "cts.zero_clock_sinks", "CTS completed with zero clock sinks."
        case "sta" if not context.no_clock:
            if reported(
                "unconstrained_endpoints",
                r"\b[1-9]\d* unconstrained endpoints\b|no clocks (?:bound|defined)",
            ):
                code, message = (
                    "sta.unconstrained_endpoints",
                    "STA reported unconstrained endpoints or no bound clock.",
                )
        case "synthesis":
            if reported(
                "blackbox_count",
                r"(?:treat(?:ed|ing)|infer(?:red|ring)).*module.*as (?:a )?black.?box",
            ) or (
                not context.no_clock
                and (
                    (number("clock_count") or 0) > 0
                    or matches(r"\bclocked design\b|^Clock port:\s*\S+")
                )
                and reported(
                    "ff_count", r"\b0 (?:FFs|flip-flops)\b|\bFF count[:=]\s*0\b", zero=True
                )
            ):
                code, message = (
                    "synthesis.blackbox_inferred",
                    "Synthesis reported a black box or zero flip-flops in a clocked design.",
                )
        case "drc" | "antenna_check":
            metric = "drc_count" if context.step_name == "drc" else "antenna_violation_count"
            if reported(
                "rules_loaded", r"\b0 rules loaded\b|loaded 0 rules\b", zero=True
            ) and reported(metric, r"\b0 violations\b", zero=True):
                code, message = (
                    "check.zero_rules_loaded",
                    "The checker reported zero violations with zero rules loaded.",
                )
    return [StepNotice(code=code, message=message, level="warning")] if code else []
