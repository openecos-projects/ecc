"""Recognize capacity failures before generic PlaceOpt failures."""

import re
from collections.abc import Mapping
from pathlib import Path

from chipcompiler.analysis.qor.context import fixed_outline
from chipcompiler.analysis.qor.triage import next_core_util
from chipcompiler.data.step.failure_types import Cause, FailureKind
from chipcompiler.data.types import RETIRED_FLOW_STEPS, StepEnum
from chipcompiler.data.workspace.config import workspace_config_path
from chipcompiler.diagnostics.core.model import make_action
from chipcompiler.utility.json import finite_number

from .parameters import core_utilization, read_toml

_CODE = "placement.area_or_density_infeasible"
_STEPS = RETIRED_FLOW_STEPS | {
    StepEnum.MACRO_PLACEMENT,
    StepEnum.PLACEMENT,
    StepEnum.CTS,
    StepEnum.ROUTING,
}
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
        "placeopt.substage_failed",
        "sizer.substage_failed",
        "physical.utilization_overflow",
    }:
        return None
    facts = dict(prior or {})
    # A carried failure may include an old area recommendation. Re-evaluate the
    # measured failure against the current target without changing its evidence.
    previous = facts.get("classification") == "UTILIZATION_OVERFLOW" and code == _CODE
    for key in ("currentCoreUtil", "suggestedCoreUtil", "estimatedCoreAreaExpansionRatio"):
        facts.pop(key, None)
    measured = finite_number(facts.get("utilization_pct", facts.get("measuredUtilizationPct")))
    limit = finite_number(facts.get("limit_pct", facts.get("limitPct")))
    if match := _MEASURED.search(text):
        measured, limit = map(float, match.groups())
        facts["evidence"] = match.group()
    elif fallback := _CAPACITY.search(text):
        facts["evidence"] = fallback.group()
        if measured is None and "DPL-0038" in fallback.group().upper():
            limit = 100
    elif (
        not previous
        and code != "physical.utilization_overflow"
        and (measured is None or code != _CODE)
    ):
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
    label = "Review cell area and outline constraints at pre_floorplan"
    suggested = None
    if workspace is not None:
        parameters = read_toml(workspace_config_path(workspace)).get_obj("params")
        current = core_utilization(parameters)
        if current is not None:
            facts["currentCoreUtil"] = current
            if measured is not None and fixed_outline(workspace, parameters) is False:
                suggested = next_core_util(current)
            if suggested is not None:
                # A geometric ratio at constant cell area. No backend growth multiplier.
                ratio = round(current / suggested, 4)
                facts.update(suggestedCoreUtil=suggested, estimatedCoreAreaExpansionRatio=ratio)
                label = (
                    f"Review a candidate from pre_floorplan with floorplan.core_util={suggested} "
                    f"(core area ratio {ratio}x at unchanged cell area)"
                )
    action = make_action(
        "fork_candidate" if suggested is not None else "inspect_inputs",
        label,
        params={"from_step": "pre_floorplan"},
        allowed_knobs=["floorplan.core_util"] if suggested is not None else None,
        ui_target="step_config",
        rerun_from_step="pre_floorplan",
        prefer_fork=True if suggested is not None else None,
    )
    return Cause(
        _CODE,
        FailureKind.INPUT_ERROR,
        f"{hint} {label}. Keep the clock period unchanged. {_WARNING}",
        facts,
        [action],
    )
