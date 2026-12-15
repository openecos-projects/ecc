"""Artifact discovery and workspace-read helpers for the signoff collector.

Split from the collector core: these mixin methods locate per-step
artifacts, read workspace configuration, and resolve step state
contracts. Shared through composition, so ``self`` is the composed
``SignoffPackageCollector``.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chipcompiler.data import (
    SkippableStepEnum,
    StepEnum,
    Workspace,
    WorkspaceStep,
    default_flow_step_category,
)
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.step import StepDirectories


class CollectorDiscoveryMixin:
    if TYPE_CHECKING:
        workspace: Workspace

        def _build_workspace_step(
            self, flow_step: FlowStepEntry, input_source: object
        ) -> WorkspaceStep | None: ...

    def _read_json(self, path: Path) -> dict:
        try:
            with open(path, encoding="utf-8") as file:
                data = json.load(file)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _read_parameters(self, path: Path) -> dict:
        """Read canonical workspace parameters; return {} when unreadable."""
        from chipcompiler.data.workspace.config import load_workspace_config

        try:
            payload = load_workspace_config(path.parent.parent)
        except (OSError, UnicodeDecodeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            payload.pop("_flow", None)
            return payload

        import tomllib

        try:
            with open(path, "rb") as file:
                data = tomllib.load(file)
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            return {}
        params = data.get("params", {})
        return params if isinstance(params, dict) else {}

    def _path_from_config(self, workspace_dir: Path, path_text: str) -> Path | None:
        if not path_text:
            return None
        path = Path(path_text)
        if not path.is_absolute():
            path = workspace_dir / path
        return path if path.is_file() else None

    def _source_path(self, workspace_dir: Path, source: Path) -> str:
        try:
            return source.relative_to(workspace_dir).as_posix()
        except ValueError:
            return str(source)

    def _review_source_path(
        self,
        workspace_dir: Path,
        source: Path | None,
        fallback: str,
    ) -> str:
        if source is None:
            return fallback
        try:
            return source.relative_to(workspace_dir).as_posix()
        except ValueError:
            return source.name

    def _find_one(
        self,
        directory: Path,
        preferred_name: str,
        pattern: str,
    ) -> tuple[Path | None, str]:
        preferred = directory / preferred_name
        if preferred.is_file():
            return preferred, ""
        matches = sorted(directory.glob(pattern)) if directory.is_dir() else []
        if len(matches) == 1:
            return matches[0], ""
        if len(matches) > 1:
            return None, "Multiple matching files found"
        return None, "Required file is missing or empty"

    def _design_from_outputs(self, workspace_dir: Path) -> str:
        for step_name, suffix in (
            (StepEnum.HARDEN.value, f"_{StepEnum.HARDEN.value}.gds"),
            (StepEnum.FILLER.value, "_filler.v.gz"),
        ):
            pattern = f"{StepDirectories.at(workspace_dir).name(step_name)}/output/*{suffix}"
            matches = sorted(workspace_dir.glob(pattern))
            if matches:
                name = matches[0].name
                if name.endswith(suffix):
                    return name[: -len(suffix)]
        return ""

    def _synthesis_output_verilog(self) -> Path | None:
        """Resolve the netlist from the Yosys step's declared output contract."""
        synthesis_name = StepEnum.SYNTHESIS.value
        synthesis_step = self._build_workspace_step(
            FlowStepEntry(
                name=synthesis_name,
                tool="yosys",
                state="",
                category=default_flow_step_category(synthesis_name).value,
                directory=StepDirectories.of(self.workspace).name(synthesis_name),
            ),
            input_source=None,
        )
        output = getattr(synthesis_step, "output", None)
        verilog = getattr(output, "verilog", None)
        return Path(verilog) if verilog else None

    def _required_step_states(self, *, require_lec: bool, lineage: Any = None) -> dict:
        required = [
            StepEnum.HARDEN.value,
            StepEnum.RCX.value,
            StepEnum.STA.value,
            StepEnum.DRC.value,
            StepEnum.LVS.value,
            StepEnum.FILLER.value,
            StepEnum.ROUTING.value,
        ]
        if require_lec:
            required.append(SkippableStepEnum.POST_ROUTE_LEC.value)
        resolved = getattr(lineage, "resolved_steps", {}) if lineage is not None else {}
        states = {}
        for step in required:
            entry = self.workspace.flow.get_step(step)
            if entry:
                states[step] = entry.get("state", "")
            elif step in resolved:
                states[step] = resolved[step].state
            else:
                states[step] = ""
        return states

    def _requires_post_route_lec(
        self,
        golden_verilog: Path | None,
        gate_verilog: Path | None,
    ) -> bool:
        if golden_verilog is None or not Path(golden_verilog).is_file():
            return False
        return bool(gate_verilog and Path(gate_verilog).is_file())
