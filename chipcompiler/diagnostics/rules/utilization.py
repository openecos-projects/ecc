"""Recognize capacity failures before generic Sizer and placement failures."""

import re
from collections.abc import Mapping
from pathlib import Path

from chipcompiler.data.step.causes import Cause
from chipcompiler.data.step.failure import FailureKind
from chipcompiler.data.workspace.config import workspace_config_path
from chipcompiler.diagnostics.model import make_action
from chipcompiler.diagnostics.parameters import core_utilization, read_toml
from chipcompiler.utility.json import finite_number

_CODE = "placement.area_or_density_infeasible"
_STEPS = {"preplace", "timing_optimization", "placement", "diff_opt", "diff_sizing", "legalization"}
_MEASURED = re.compile(
    r"(?:\butilization\s*[:=]?\s*|area exceeded core capacity \()(\d{1,8}(?:\.\d+)?)\s*%\s*"
    r"(?:is larger than|is greater than|exceeds|>)\s*(?:the\s+)?(\d{1,3}(?:\.\d+)?)\s*%",
    re.I,
)
_CAPACITY = re.compile(
    r"\[ERROR DPL-0038\]\s+Utilization greater than 100%, impossible to legalize"
    r"|\barea exceed(?:s|ed) (?:the )?(?:available )?core capacity"
    r"|\butilization\s*>\s*99(?:\.0+)?%",
    re.I,
)
_WARNING = "A fixed-frame constraint may prevent core expansion. Verify the die and core bounds."


def overflow_cause(
    step: str | None,
    text: str,
    workspace: Path | None,
    *,
    code: str = "",
    prior: Mapping[str, object] | None = None,
) -> Cause | None:
    if step not in _STEPS or code not in {
        "",
        _CODE,
        "step.tool_error",
        "step.input_error",
        "step.failed",
        "tool.unclassified_failure",
        "sizer.substage_failed",
        "physical.utilization_overflow",
    }:
        return None
    facts = dict(prior or {})
    if facts.get("classification") == "UTILIZATION_OVERFLOW":
        return None
    measured = finite_number(facts.get("utilization_pct", facts.get("measuredUtilizationPct")))
    limit = finite_number(facts.get("limit_pct", facts.get("limitPct")))
    if match := _MEASURED.search(text):
        measured, limit = map(float, match.groups())
        facts["evidence"] = match.group()
    elif fallback := _CAPACITY.search(text):
        facts["evidence"] = fallback.group()
        if measured is None and "DPL-0038" in fallback.group().upper():
            limit = 100
    elif code != "physical.utilization_overflow" and (measured is None or code != _CODE):
        return None
    if limit is None:
        limit = 99
    if measured is not None and measured <= limit:
        return None

    facts.update(
        classification="UTILIZATION_OVERFLOW",
        measuredUtilizationPct=measured,
        limitPct=limit,
        fixedFrameWarning=_WARNING,
        clockPeriodUnchanged=True,
    )
    hint = "Cell area exceeded core capacity."
    if measured is not None:
        facts.update(utilization_pct=measured, limit_pct=limit)
        hint = f"Cell area exceeded core capacity ({measured:.2f}% > {limit:.2f}% limit)."
    label = "Fork a lower-utilization candidate from pre_floorplan"
    if workspace is not None:
        current = core_utilization(read_toml(workspace_config_path(workspace)).get_obj("params"))
        if current is not None:
            facts["currentCoreUtil"] = current
            # Hold cell area constant. Leave headroom for sizing and legalization.
            suggested = round(max(0.35, min(0.55, current - 0.15)), 2)
            if suggested < current:
                ratio = round(current / suggested, 4)
                facts.update(suggestedCoreUtil=suggested, estimatedCoreAreaExpansionRatio=ratio)
                label += f" with floorplan.core_util={suggested} (estimated core area {ratio}x)"
    action = make_action(
        "fork_candidate",
        label,
        params={"from_step": "pre_floorplan"},
        allowed_knobs=["floorplan.core_util"],
        ui_target="step_config",
        rerun_from_step="pre_floorplan",
        prefer_fork=True,
    )
    return Cause(
        _CODE,
        FailureKind.INPUT_ERROR,
        f"{hint} {label}. Keep the clock period unchanged. {_WARNING}",
        facts,
        [action],
    )
