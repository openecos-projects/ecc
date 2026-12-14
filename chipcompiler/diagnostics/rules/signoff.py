"""Checker execution and signoff findings have different recovery actions."""

import re

from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.step.causes import Cause
from chipcompiler.data.step.failure import FailureKind
from chipcompiler.diagnostics.model import ActionTier
from chipcompiler.utility.json import finite_number
from chipcompiler.utility.tool_log import LineLevel

from .context import StepDiagnosticContext
from .patterns import Pattern, diagnosed

_SPEF = r"(?:SPEF|\.spef\b).*?(?:missing|does not exist|not found)|missing (?:corner )?SPEF"
_INPUTS = {
    "sta": (
        Pattern("sta.spef_missing", _SPEF, "rcx"),
        Pattern(
            "sta.unconstrained", r"[1-9]\d* unconstrained endpoints|no clocks (?:bound|defined)"
        ),
    ),
    "rcx": (
        Pattern(
            "rcx.geometry_invalid",
            r"Invalid (?:capacitance|resistance) geometry|etch creates overlapping",
            target="agent",
        ),
        Pattern(
            "rcx.spef_or_tech_missing",
            _SPEF + r"|(?:RC tech|layer.?map).*?(?:missing|not found)"
            r"|RCX extraction (?:artifact is missing|produced no SPEF)",
        ),
    ),
    "harden": (
        Pattern(
            "harden.export_failed",
            r"(?P<substage>gds_merge|abstract_lef|timing_lib).*?(?:failed|missing)",
        ),
    ),
}


def _location(data: dict) -> dict[str, object]:
    violations = data.get("violations")
    if isinstance(violations, list) and violations and isinstance(violations[0], dict):
        return {k: v for k, v in violations[0].items() if k in {"net", "rule", "layer", "x", "y"}}
    distribution = data.get("distribution")
    if isinstance(distribution, dict):
        for rule, body in distribution.items():
            layers = body.get("layers") if isinstance(body, dict) else None
            if isinstance(layers, dict):
                for layer, item in layers.items():
                    if (
                        isinstance(item, dict)
                        and isinstance(item.get("number"), int)
                        and item["number"] > 0
                    ):
                        return {"rule": rule, "layer": layer}
    return {}


def _gate_value(context: StepDiagnosticContext, metric: str) -> int | float | None:
    value = context.qor_metrics.get(metric, {}).get("value")
    if value is not None:
        return finite_number(value)
    for item in context.checklist_items:
        if item.get("state") == "failed" and item.get("owner") == "qor":
            match = re.search(
                rf"\b{metric}=(-?\d+(?:\.\d+)?) \(required ", str(item.get("summary", ""))
            )
            if match:
                return finite_number(float(match[1]))
    return None


def signoff(step: str, context: StepDiagnosticContext) -> Cause | None:
    text = context.terminal_text()
    if any(line.level is LineLevel.CRASH for line in context.closing) or re.search(
        r"segmentation fault|worker exited with code -(?:11|6)\b", text, re.I
    ):
        return diagnosed(
            f"{step}.tool_crash", step, {"evidence": text[-400:]}, kind=FailureKind.TOOL_CRASH
        )
    for rule in _INPUTS.get(step, ()):
        if cause := rule.match(context):
            return cause
    if step in {"drc", "lvs"}:
        feature = context.feature_data
        count = _gate_value(context, f"{step}_count")
        if count is None:
            count = finite_number(feature.get("number" if step == "drc" else "violation_count"))
        if count is None:
            match = re.search(
                r"^\s*(?:Total (?:DRC |LVS )?violations|Violation count)\s*[:=]\s*(\d{1,12})\s*$",
                context.report_text,
                re.I | re.M,
            )
            if match:
                count = int(match[1])
        if count is not None and count > 0 and float(count).is_integer():
            return diagnosed(
                f"{step}.violations_detected",
                step,
                {"count": int(count), **_location(feature)},
                target="chip_viewer.coords",
                tier=ActionTier.DECISION,
                kind=FailureKind.TOOL_ERROR,
            )
        if re.search(r"(?:report|\.rpt).*?stale|stale .*report", text, re.I):
            return diagnosed(f"{step}.report_stale", step, {"evidence": text[-400:]})
        if re.search(
            r"(?:report|\.rpt).*?(?:missing|not found|does not"
            r" exist)|(?:missing|did not produce).*report",
            text,
            re.I,
        ):
            return diagnosed(
                f"{step}.report_missing",
                step,
                {"evidence": text[-400:]},
                kind=FailureKind.OUTPUTS_MISSING,
            )
        if count is None and (
            stale := [path for path in context.stale_reports if path != CHECKLIST_FILENAME]
        ):
            return diagnosed(f"{step}.report_stale", step, {"paths": stale})
        report_path = f"report/{step}.rpt"
        if (
            count is None
            and context.step_dir
            and "did not produce the required outputs" in text
            and not (context.step_dir / report_path).is_file()
        ):
            return diagnosed(
                f"{step}.report_missing",
                step,
                {"path": report_path},
                kind=FailureKind.OUTPUTS_MISSING,
            )
    if step == "sta":
        for mode in ("setup", "hold"):
            record = context.qor_metrics.get(f"sta_{mode}_wns", {})
            slack = _gate_value(context, f"sta_{mode}_wns")
            if isinstance(slack, (float, int)) and slack < 0:
                facts = {"slack": slack, "analysis": mode}
                if scenario := record.get("corner_context") or record.get("corner"):
                    facts["scenario"] = scenario
                return diagnosed(
                    "sta.timing_violation",
                    step,
                    facts,
                    target="agent",
                    tier=ActionTier.DECISION,
                    kind=FailureKind.TOOL_ERROR,
                )
    return None
