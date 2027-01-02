"""Freeze inherited entry inputs and bound a staged derived workspace's flow."""

import shutil
from contextlib import suppress
from pathlib import Path

from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.handshake.inputs import step_inputs
from chipcompiler.data.parameter import save_parameter
from chipcompiler.data.types import LEC_STEP_TOOLS
from chipcompiler.data.workspace.config import FLOW_POLICY_KEYS, flow_section_from_flow_config
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.inputs import origin_timing_parameters, persist_origin_inputs
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.range import (
    _step_index as _step_index,
)
from chipcompiler.data.workspace.range import (
    bounded_indices as bounded_indices,
)
from chipcompiler.data.workspace.range import (
    entry_golden_verilog,
    range_requires_def,
    validate_lec_golden,
)
from chipcompiler.data.workspace.range import (
    validate_entry_outputs as validate_entry_outputs,
)
from chipcompiler.data.workspace.refresh import refresh_workspace_config
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.workspace.clone import remove_workspace_copy
from chipcompiler.engine.workspace.paths import relocate_input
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
    first = selected[0]
    if start or first["tool"] in LEC_STEP_TOOLS:
        entry = flow.workspace_steps[start]
        inputs = step_inputs(entry)
        entry_def = inputs.design.def_
        entry_verilog = validate_entry_outputs(
            inputs.design.verilog, entry_def, entry.name, require_def=range_requires_def(selected)
        )
        source = source or workspace.directory
        reference = entry_golden_verilog(
            workspace, first, flow.workspace_steps[:start], entry=entry
        )
        golden = relocate_input(reference.path, source, workspace.directory)
        if entry.tool in LEC_STEP_TOOLS:
            validate_lec_golden(golden, entry_verilog, entry.name)
        elif reference.declared and (golden is None or not golden.is_file()):
            raise WorkspaceLifecycleError(
                "step_input_missing", f"Declared golden netlist is missing: {golden}"
            )
        elif golden is not None and (not golden.is_file() or golden.samefile(entry_verilog)):
            golden = None
        workspace.design.golden_verilog = golden
        if start:
            _freeze_entry_inputs(workspace, entry_verilog, entry_def, selected, source, pruned_dirs)

    workspace.flow.data["steps"] = selected
    workspace.flow.data.pop("run_id", None)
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
    if not save_parameter(workspace.parameters):
        raise OSError("Failed to persist derived flow range")
    # Reset saves the trimmed ledger. Keep the full suffix for artifact cleanup,
    # including steps beyond the new endpoint.
    prepare_steps_for_rerun(workspace, flow, flow.workspace_steps[start:])
    for directory in pruned_dirs:
        candidate = workspace.directory / directory
        if candidate.is_dir() and path_is_within(candidate, workspace.directory):
            remove_workspace_copy(candidate)
    # Minimal staged workspaces may intentionally omit generated configs.
    with suppress(FileNotFoundError):
        refresh_workspace_config(workspace)
    flow.create_step_workspaces(executable_steps=set())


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
    # The entry's reference is already bound as the workspace golden.
    for row in selected[1:]:
        info = row.get("info", {})
        if path := info.get("golden_verilog"):
            original = relocate_input(workspace.directory / path, source, workspace.directory)
            overrides.append((row["name"], info, original))
    origin.rename(backup)
    origin.mkdir()
    workspace.pdk.sdc = relocate_input(workspace.pdk.sdc, origin, backup)
    workspace.pdk.spef = relocate_input(workspace.pdk.spef, origin, backup)
    golden = relocate_input(workspace.design.golden_verilog, origin, backup)
    workspace.design.input_filelist = None
    workspace.parameters.data.pop("file_list", None)
    workspace.parameters.data["_input_mode"] = "postSynthesis"
    entry_verilog = relocate_input(netlist, origin, backup)
    entry_def = relocate_input(def_path, origin, backup)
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
        original = relocate_input(path, origin, backup)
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
