"""Validate derivation boundaries and required files without mutating the workspace."""

from pathlib import Path

from chipcompiler.data.flow.insertion import inserted_step_kind
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError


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
