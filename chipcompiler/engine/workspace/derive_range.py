"""Freeze inherited entry inputs and bound a staged derived workspace's flow."""

import shutil
from contextlib import suppress
from pathlib import Path

from chipcompiler.data import (
    Workspace,
    inserted_step_kind,
    refresh_workspace_config,
    save_parameter,
)
from chipcompiler.data.workspace.config import FLOW_POLICY_KEYS, flow_section_from_flow_config
from chipcompiler.data.workspace.inputs import origin_timing_parameters, persist_origin_inputs
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
from chipcompiler.engine.workspace.reset import prepare_steps_for_rerun


def bound_derived_flow(
    workspace: Workspace, flow: EngineFlow, from_step: str, through_step: str
) -> None:
    records = workspace.flow.steps()
    names = [record["name"] for record in records]
    start, end = bounded_indices(names, from_step, through_step)
    last_step = through_step
    if start:
        entry = flow.workspace_steps[start]
        synthesis_golden = _synthesis_golden_verilog(flow, start, entry.input.verilog)
        _freeze_entry_inputs(
            workspace,
            entry.input.verilog,
            entry.input.def_,
            entry.name,
            fallback_golden=synthesis_golden,
        )

    # Clear every downstream artifact before dropping ledger entries, so stale
    # outputs beyond the new endpoint cannot be mistaken for results of this flow.
    prepare_steps_for_rerun(workspace, flow, flow.workspace_steps[start:])
    workspace.flow.data["steps"] = records[start : end + 1]
    first = workspace.flow.data["steps"][0]
    first.pop("input_step", None)
    info = first.get("info", {})
    info.pop("input_step", None)
    if workspace.design.golden_verilog is not None:
        first.setdefault("info", {})["golden_verilog"] = str(workspace.design.golden_verilog)
    config = {
        "start_step": names[start],
        "end_step": last_step,
        **{
            key: value
            for key, value in workspace.parameters.data.get("_flow", {}).items()
            if key in FLOW_POLICY_KEYS
        },
    }
    workspace.parameters.data["_flow"] = flow_section_from_flow_config(config)
    if not save_parameter(workspace.parameters) or not flow.save():
        raise OSError("Failed to persist derived flow range")
    # Minimal staged workspaces may intentionally omit generated configs.
    with suppress(FileNotFoundError):
        refresh_workspace_config(workspace)
    flow.create_step_workspaces(executable_steps=set())


def bounded_indices(names: list[str], from_step: str, through_step: str) -> tuple[int, int]:
    start = _step_index(names, from_step) if from_step else 0
    end = _step_index(names, through_step)
    for index in (start, end):
        if inserted_step_kind(names[index]):
            raise WorkspaceLifecycleError(
                "invalid_flow_range",
                f"{names[index]} is an inserted step and cannot bound a flow range; "
                "use the step it is inserted after",
            )
    # The inserted steps after the last step check it and stay with it.
    while end + 1 < len(names) and inserted_step_kind(names[end + 1]):
        end += 1
    if start > end:
        raise WorkspaceLifecycleError(
            "invalid_flow_range", f"Flow range is reversed: {from_step} -> {through_step}"
        )
    return start, end


def _step_index(names: list[str], name: str) -> int:
    identity = str(name)
    for index, candidate in enumerate(names):
        if str(candidate) == identity:
            return index
    raise WorkspaceLifecycleError("flow_step_not_found", f"Flow Step not found: {name}")


def validate_entry_outputs(netlist: Path | None, def_path: Path | None, step: str) -> None:
    for role, path in (("netlist", netlist), ("DEF", def_path)):
        required = role == "netlist" or step != "pre_floorplan"
        if required and (path is None or not path.is_file()):
            raise WorkspaceLifecycleError(
                "step_input_missing", f"{step} requires an existing source output {role}: {path}"
            )


def _synthesis_golden_verilog(
    flow: EngineFlow, start: int, entry_verilog: Path | None
) -> Path | None:
    """Return the upstream synthesis netlist when present and distinct from *entry_verilog*."""
    from chipcompiler.data import StepEnum

    entry_resolved = (
        entry_verilog.resolve() if entry_verilog is not None and entry_verilog.exists() else None
    )
    for step in flow.workspace_steps[:start]:
        if getattr(step, "name", "") != StepEnum.SYNTHESIS.value:
            continue
        verilog = getattr(getattr(step, "output", None), "verilog", None)
        if verilog is not None and Path(verilog).is_file():
            candidate = Path(verilog)
            if entry_resolved is not None and candidate.resolve() == entry_resolved:
                return None
            return candidate
    return None


def _freeze_entry_inputs(
    workspace: Workspace,
    netlist: Path | None,
    def_path: Path | None,
    step: str,
    *,
    fallback_golden: Path | None = None,
) -> None:
    validate_entry_outputs(netlist, def_path, step)
    origin = workspace.directory / "origin"
    backup = workspace.directory / ".derive-origin"
    origin.rename(backup)
    origin.mkdir()
    workspace.pdk.sdc = _relocated_input(workspace.pdk.sdc, origin, backup)
    workspace.pdk.spef = _relocated_input(workspace.pdk.spef, origin, backup)
    golden_source = workspace.design.golden_verilog or fallback_golden
    golden = _relocated_input(golden_source, origin, backup)
    workspace.design.input_filelist = None
    workspace.parameters.data.pop("file_list", None)
    workspace.parameters.data["_input_mode"] = "postSynthesis"
    entry_def = _relocated_input(def_path, origin, backup)
    persist_origin_inputs(
        workspace,
        origin,
        workspace.directory,
        origin_def=entry_def if entry_def and entry_def.is_file() else None,
        origin_verilog=_relocated_input(netlist, origin, backup),
        input_filelist=None,
        golden_verilog=golden,
        timing_parameters=origin_timing_parameters(workspace),
    )
    shutil.rmtree(backup)


def _relocated_input(path: Path | None, origin: Path, backup: Path) -> Path | None:
    if path is None or not path.is_relative_to(origin):
        return path
    return backup / path.relative_to(origin)
