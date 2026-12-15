"""Step-specific terminal errors with evidence captured from the matching line."""

import json
import re
import tomllib
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.step.causes import Cause
from chipcompiler.data.step.failure import FailureKind
from chipcompiler.diagnostics.model import ActionTier, make_action
from chipcompiler.utility.json import finite_number

from .context import StepDiagnosticContext


def _suggested_core_util(workspace_dir: Path | None) -> float | None:
    if workspace_dir is None:
        return None
    params_path = workspace_dir / "home/params.toml"
    with suppress(OSError, ValueError):
        data = tomllib.loads(params_path.read_text(encoding="utf-8"))
        core = (data.get("params") or {}).get("core")
        if isinstance(core, dict):
            raw = core.get("utilitization", core.get("utilization"))
            current = finite_number(raw)
            if current is not None and current > 0.40:
                return round(max(0.35, min(0.60, current - 0.20)), 2)
    return None


def diagnosed(
    code: str,
    step: str,
    facts: dict[str, object],
    *,
    target: str = "step_config",
    tier: ActionTier = ActionTier.GUIDED,
    fork: bool = False,
    kind: FailureKind = FailureKind.INPUT_ERROR,
    workspace_dir: Path | None = None,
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
    label = f"Review {code.replace('.', ' ').replace('_', ' ')}"
    hint = label
    action_params: dict[str, object] = facts
    cli_command = f"ecc run --only {step}"
    if fork:
        action_params = {"from_step": step}
        if step == "pre_floorplan":
            label = (
                "Fork a lower-utilization candidate from pre_floorplan to adjust "
                "floorplan.core_util"
            )
            if (suggested := _suggested_core_util(workspace_dir)) is not None:
                action_params["params"] = {"floorplan.core_util": suggested}
            util_pct = facts.get("utilization_pct")
            limit_pct = facts.get("limit_pct")
            if isinstance(util_pct, (int, float)) and isinstance(limit_pct, (int, float)):
                hint = (
                    f"Cell area exceeded core capacity ({util_pct:.2f}% > {limit_pct:.2f}% limit). "
                    "Fork a candidate from pre_floorplan with a lower floorplan.core_util."
                )
            else:
                hint = (
                    "Cell area exceeded core capacity (utilization > 100%, impossible to "
                    "legalize). Fork a candidate from pre_floorplan with a lower "
                    "floorplan.core_util."
                )
        else:
            label = (
                "Fork a placement candidate to adjust place.target_density or floorplan.core_util"
            )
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
                if key in {"unrouted_nets", "line", "x", "y", "utilization_pct", "limit_pct"} and (
                    len(value) > 32
                ):
                    return None
                facts[key] = (
                    int(value)
                    if key in {"unrouted_nets", "line"}
                    else float(value)
                    if key in {"x", "y", "utilization_pct", "limit_pct"}
                    else value
                )
        return diagnosed(
            self.code,
            self.step or context.step_name,
            facts,
            target=self.target,
            fork=self.fork,
            workspace_dir=context.workspace_dir,
        )
