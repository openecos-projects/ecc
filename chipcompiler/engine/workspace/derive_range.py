"""Freeze inherited entry inputs and bound a staged derived workspace's flow."""

import shutil
from contextlib import suppress
from pathlib import Path

from chipcompiler.data import (
    StepEnum,
    Workspace,
    inserted_step_kind,
    refresh_workspace_config,
    save_parameter,
)
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.workspace.config import FLOW_POLICY_KEYS, flow_section_from_flow_config
from chipcompiler.data.workspace.inputs import origin_timing_parameters, persist_origin_inputs
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
from chipcompiler.engine.workspace.reset import prepare_steps_for_rerun
from chipcompiler.utility.path import path_is_within


def bound_derived_flow(
    workspace: Workspace,
    flow: EngineFlow,
    from_step: str,
    through_step: str,
    *,
    source: Path | None = None,
    pruned_dirs: frozenset[str] = frozenset(),
) -> None:
    records = workspace.flow.steps()
    names = [record["name"] for record in records]
    start, end = bounded_indices(names, from_step, through_step)
    selected = records[start : end + 1]
    if start:
        entry = flow.workspace_steps[start]
        validate_entry_outputs(entry.input.verilog, entry.input.def_, entry.name)
        source = source or workspace.directory
        workspace.design.golden_verilog = _resolve_golden_verilog(
            workspace, flow, start, entry.input.verilog, source
        )
        _freeze_entry_inputs(
            workspace, entry.input.verilog, entry.input.def_, selected, source, pruned_dirs
        )

    # Clear every downstream artifact before dropping ledger entries, so stale
    # outputs beyond the new endpoint cannot be mistaken for results of this flow.
    prepare_steps_for_rerun(workspace, flow, flow.workspace_steps[start:])
    workspace.flow.data["steps"] = selected
    first = selected[0]
    first.pop("input_step", None)
    info = first.get("info", {})
    info.pop("input_step", None)
    if workspace.design.golden_verilog is not None:
        first.setdefault("info", {})["golden_verilog"] = str(workspace.design.golden_verilog)
    elif start:
        info.pop("golden_verilog", None)
    config = {
        "start_step": names[start],
        "end_step": through_step,
        **{
            key: value
            for key, value in workspace.parameters.data.get("_flow", {}).items()
            if key in FLOW_POLICY_KEYS
        },
    }
    workspace.parameters.data["_flow"] = flow_section_from_flow_config(config)
    if not save_parameter(workspace.parameters) or not flow.save():
        raise OSError("Failed to persist derived flow range")
    # The initial flow walk can recreate empty directories even for skipped copies.
    for directory in pruned_dirs:
        candidate = workspace.directory / directory
        if candidate.is_dir() and path_is_within(candidate, workspace.directory):
            shutil.rmtree(candidate)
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


def _staged_input(path: Path, source: Path, staging: Path) -> Path:
    # Skipped directories are readable only in the locked source. Prefer the
    # staged copy when present, even if hardlinking fell back to copying.
    if path.is_relative_to(source):
        local = staging / path.relative_to(source)
        if local.is_file():
            return local
    elif path.is_relative_to(staging) and not path.is_file():
        candidate = source / path.relative_to(staging)
        if candidate.is_file():
            return candidate
    return path


def _resolve_golden_verilog(
    workspace: Workspace, flow: EngineFlow, start: int, entry_verilog: Path, source: Path
) -> Path | None:
    """Keep the LEC reference across origin replacement, unless it is the entry itself."""
    golden = workspace.design.golden_verilog
    if golden is not None:
        golden = _staged_input(golden, source, workspace.directory)
        if not golden.is_file():
            raise WorkspaceLifecycleError(
                "step_input_missing", f"declared golden netlist is missing: {golden}"
            )
    else:
        for index, step in enumerate(flow.workspace_steps):
            if step.name == StepEnum.SYNTHESIS.value:
                golden = step.output.verilog if index < start else None
                break
        else:
            # A post-synthesis ledger can carry its original golden only as the entry.
            golden = workspace.design.origin_verilog
    if golden is None or not golden.is_file() or golden.samefile(entry_verilog):
        return None
    return golden


def _freeze_entry_inputs(
    workspace: Workspace,
    netlist: Path,
    def_path: Path | None,
    selected: list[FlowStepEntry],
    source: Path,
    pruned_dirs: frozenset[str],
) -> None:
    origin = workspace.directory / "origin"
    backup = workspace.directory / ".derive-origin"
    overrides = []
    for row in selected:
        info = row.get("info", {})
        if path := info.get("golden_verilog"):
            original = _staged_input(workspace.directory / path, source, workspace.directory)
            overrides.append((row["name"], info, original))
    origin.rename(backup)
    origin.mkdir()
    workspace.pdk.sdc = _relocated_input(workspace.pdk.sdc, origin, backup)
    workspace.pdk.spef = _relocated_input(workspace.pdk.spef, origin, backup)
    golden = _relocated_input(workspace.design.golden_verilog, origin, backup)
    workspace.design.input_filelist = None
    workspace.parameters.data.pop("file_list", None)
    workspace.parameters.data["_input_mode"] = "postSynthesis"
    entry_verilog = _relocated_input(netlist, origin, backup)
    entry_def = _relocated_input(def_path, origin, backup)
    persist_origin_inputs(
        workspace,
        origin,
        workspace.directory,
        origin_def=entry_def if entry_def and entry_def.is_file() else None,
        origin_verilog=entry_verilog,
        input_filelist=None,
        golden_verilog=golden,
        timing_parameters=origin_timing_parameters(workspace),
    )
    # A step-local LEC reference takes precedence over the workspace golden.
    removed = {
        backup,
        *(root / name for root in (source, workspace.directory) for name in pruned_dirs),
    }
    for name, info, path in overrides:
        original = _relocated_input(path, origin, backup)
        if original is None or not original.is_file():
            continue
        if golden is not None and original.samefile(golden):
            info["golden_verilog"] = str(workspace.design.golden_verilog)
        elif entry_verilog is not None and original.samefile(entry_verilog):
            if workspace.design.golden_verilog is None:
                info.pop("golden_verilog", None)
            else:
                info["golden_verilog"] = str(workspace.design.origin_verilog)
        elif removed.intersection(original.parents):
            frozen = origin / f"golden_{name}_{original.name}"
            with original.open("rb") as src, frozen.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            info["golden_verilog"] = str(frozen)
    shutil.rmtree(backup)


def _relocated_input(path: Path | None, origin: Path, backup: Path) -> Path | None:
    if path is None or not path.is_relative_to(origin):
        return path
    return backup / path.relative_to(origin)
