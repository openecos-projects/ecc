"""Validate derivation boundaries and required files without mutating the workspace."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.flow.insertion import inserted_step_kind
from chipcompiler.data.types import LEC_STEP_TOOLS, StepEnum
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep


@dataclass(frozen=True)
class EntryGolden:
    """A declared golden is required even when upstream steps have yet to run."""

    path: Path | None
    declared: bool


def entry_golden_verilog(
    workspace: Workspace,
    first: FlowStepEntry,
    earlier: Iterable[WorkspaceStep | None],
    *,
    entry: WorkspaceStep | None = None,
) -> EntryGolden:
    """Select the reference for a fork before relocating or verifying its inputs."""
    explicit = first.get("info", {}).get("golden_verilog")
    if entry is not None and first["tool"] in LEC_STEP_TOOLS:
        from chipcompiler.data.handshake.inputs import step_inputs

        return EntryGolden(
            step_inputs(entry).golden_verilog,
            declared=bool(explicit or workspace.design.golden_verilog),
        )
    if explicit:
        return EntryGolden(workspace.directory / explicit, declared=True)
    if workspace.design.golden_verilog:
        return EntryGolden(workspace.design.golden_verilog, declared=True)
    for step in earlier:
        if step and step.name == StepEnum.SYNTHESIS.value and step.output.verilog:
            return EntryGolden(step.output.verilog, declared=False)
    return EntryGolden(workspace.design.origin_verilog, declared=False)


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


def _require_entry_file(step: str, role: str, path: Path | None) -> Path:
    if path is None or not path.is_file():
        raise WorkspaceLifecycleError(
            "step_input_missing", f"Cannot verify required {step} source output {role}: {path}"
        )
    return path


def range_requires_def(selected: Sequence[Mapping[str, object]]) -> bool:
    return selected[0].get("name") not in {"pre_floorplan", "lec@synthesis"} and any(
        row.get("tool") not in LEC_STEP_TOOLS for row in selected
    )


def validate_entry_outputs(
    netlist: Path | None, def_path: Path | None, step: str, *, require_def: bool | None = None
) -> Path:
    verilog = _require_entry_file(step, "netlist", netlist)
    if require_def is None:
        require_def = step != "pre_floorplan"
    if require_def:
        _require_entry_file(step, "DEF", def_path)
    return verilog


def validate_lec_golden(
    golden: Path | None,
    gate: Path | None,
    step: str,
    *,
    raw_golden: Path | None = None,
    raw_gate: Path | None = None,
) -> None:
    gate = _require_entry_file(step, "netlist", gate)
    golden = _require_entry_file(step, "golden netlist", golden)
    # Staging can split hardlinks and dereference symlinks. Compare both names
    # of each input while they still refer to the source filesystem.
    references = {golden}
    gates = {gate}
    if raw_golden and raw_golden.is_file():
        references.add(raw_golden)
    if raw_gate and raw_gate.is_file():
        gates.add(raw_gate)
    if any(reference.samefile(candidate) for reference in references for candidate in gates):
        raise WorkspaceLifecycleError(
            "step_input_missing", f"{step} requires a distinct golden netlist: {golden}"
        )
