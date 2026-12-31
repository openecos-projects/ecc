"""Step-specific terminal errors with evidence captured from the matching line."""

import json
import re
from dataclasses import dataclass

from chipcompiler.data.step.failure_types import Cause, FailureKind
from chipcompiler.data.types import RETIRED_STEP_MIGRATIONS
from chipcompiler.diagnostics.core.model import ActionTier, make_action

from .context import StepDiagnosticContext


def diagnosed(
    code: str,
    step: str,
    facts: dict[str, object],
    *,
    target: str = "step_config",
    tier: ActionTier = ActionTier.GUIDED,
    fork: bool = False,
    kind: FailureKind = FailureKind.INPUT_ERROR,
) -> Cause:
    if code == "macro.manual_placement_required":
        action = make_action(
            "open_macro_editor",
            "Place macros in Chip Viewer",
            tier=tier,
            ui_target=target,
            cli_command="ecc chipview --step macro_placement",
            rerun_from_step=step,
        )
        return Cause(
            code,
            FailureKind.GATE_BLOCKED,
            "Open Chip Viewer to place macros, save macro placements, and resume the flow.",
            facts,
            [action],
        )
    step = RETIRED_STEP_MIGRATIONS.get(step, step)
    topic = code.removeprefix("sizer.").removeprefix("legalization.")
    label = f"Review {topic.replace('.', ' ').replace('_', ' ')}"
    hint = label
    action_params: dict[str, object] = facts
    cli_command = f"ecc run --only {step}"
    if fork:
        action_params = {"from_step": step}
        label = "Fork a placement candidate to adjust place.target_density or floorplan.core_util"
        hint = label
        encoded = json.dumps(action_params, separators=(",", ":"))
        cli_command = (
            f"ecc workspace repair --action fork_candidate --params '{encoded}' "
            "--target-workspace <candidate> --dry-run"
        )
    action = make_action(
        "fork_candidate" if fork else code,
        label,
        tier=tier,
        params=action_params,
        ui_target=target,
        cli_command=cli_command,
        rerun_from_step=step,
        prefer_fork=True if fork else None,
    )
    return Cause(code, kind, hint, facts, [action])


@dataclass(frozen=True)
class Pattern:
    code: str
    expression: str
    step: str = ""
    target: str = "step_config"
    fork: bool = False
    substage: str = ""

    def match(self, context: StepDiagnosticContext) -> Cause | None:
        match = re.search(self.expression, context.terminal_text(), re.I | re.M)
        if not match:
            return None
        facts: dict[str, object] = {"evidence": match.group()}
        if self.substage:
            facts["substage"] = self.substage
        for key, value in match.groupdict().items():
            if value is not None:
                if key in {"unrouted_nets", "line", "x", "y"} and (len(value) > 32):
                    return None
                facts[key] = (
                    int(value)
                    if key in {"unrouted_nets", "line"}
                    else float(value)
                    if key in {"x", "y"}
                    else value
                )
        return diagnosed(
            self.code,
            self.step or context.step_name,
            facts,
            target=self.target,
            fork=self.fork,
        )
