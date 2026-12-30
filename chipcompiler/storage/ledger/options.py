"""Persist workspace flow controls and execution preferences."""

from copy import deepcopy

from chipcompiler.data.flow.controls import (
    CLOCK_TREE_KEY,
    GEOMETRY_KEY,
    OPTIONS_KEY,
    SNAPSHOT_KEY,
    clock_tree_requested,
    declared_step_subprocess,
    geometry_snapshot_codec,
    geometry_snapshot_requested,
    keep_step_data,
    project_flow_options,
    skip_display_plots_requested,
)

from .writer import save_ledger

__all__ = [
    "CLOCK_TREE_KEY",
    "GEOMETRY_KEY",
    "OPTIONS_KEY",
    "SNAPSHOT_KEY",
    "clock_tree_requested",
    "declared_step_subprocess",
    "geometry_snapshot_codec",
    "geometry_snapshot_requested",
    "keep_step_data",
    "save_step_subprocess",
    "skip_display_plots_requested",
    "sync_flow_options_projection",
]


def sync_flow_options_projection(workspace, *, persist: bool = False) -> bool:
    """Refresh effective output controls and optionally persist changed options."""
    changed = project_flow_options(workspace)
    if persist and changed:
        # Resolve the current writer here. Execution preferences retain their own
        # patchable save_ledger binding for data.workspace.execution callers.
        from .writer import save_ledger as persist_ledger

        if not persist_ledger(workspace.flow):
            raise OSError("Failed to persist flow options projection")
    return changed


def save_step_subprocess(flow, *, value: bool) -> None:
    """Persist one preference without changing steps or other option fields."""
    if not isinstance(value, bool):
        raise ValueError("step_subprocess must be a boolean")
    declared_step_subprocess(flow.data)
    previous = deepcopy(flow.data)
    options = flow.data.setdefault("options", {})
    execution = options.setdefault("execution", {})
    execution["step_subprocess"] = value
    if not save_ledger(flow):
        flow.data = previous
        raise OSError("Failed to persist workspace execution preferences")
