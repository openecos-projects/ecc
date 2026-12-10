"""Step-specific terminal errors with evidence captured from the matching line."""

import re
from dataclasses import dataclass

from chipcompiler.data.step.causes import Cause
from chipcompiler.data.step.failure import FailureKind
from chipcompiler.diagnostics.model import ActionTier, make_action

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
    label = f"Review {code.replace('.', ' ').replace('_', ' ')}"
    if fork:
        label = "Fork a placement candidate to adjust place.target_density or floorplan.core_util"
    action = make_action(
        "fork_candidate" if fork else code,
        label,
        tier=tier,
        params={"from_step": step} if fork else facts,
        ui_target=target,
        cli_command=f"ecc run --only {step}",
        rerun_from_step=step,
        prefer_fork=True if fork else None,
    )
    return Cause(code, kind, label, facts, [action])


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
                if key in {"unrouted_nets", "line", "x", "y"} and len(value) > 32:
                    return None
                facts[key] = (
                    int(value)
                    if key in {"unrouted_nets", "line"}
                    else float(value)
                    if key in {"x", "y"}
                    else value
                )
        return diagnosed(
            self.code, self.step or context.step_name, facts, target=self.target, fork=self.fork
        )
