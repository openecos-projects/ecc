"""Read the configuration projection at a committed workspace revision."""

from pathlib import Path
from typing import Any

from chipcompiler.data.config_params.common import ParamSchema
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.sizer import rc_edits, validate_rc_edits
from chipcompiler.engine.snapshot.store import EngineeringSnapshotError, open_workspace_snapshot
from chipcompiler.engine.workspace.projection import build_workspace_configuration_projection
from chipcompiler.storage.workspace import load_workspace
from chipcompiler.utility.json import JsonReadError, json_read_strict


def check_sizer_configuration(workspace: Any, changes: list[tuple[ParamSchema, object]]) -> None:
    """Validate a complete RC patch before saving parameters or invalidating any step."""
    edits = rc_edits(changes)
    if not edits:
        return
    path = workspace.config.get("sizer")
    try:
        config = json_read_strict(path) if path else None
        validate_rc_edits(config, edits, require_active=False)
    except (OSError, JsonReadError, ValueError, RecursionError) as exc:
        raise WorkspaceLifecycleError("invalid_parameter", str(exc)) from exc


def read_workspace_configuration(workspace: Any, *, strict: bool = False) -> dict[str, Any]:
    projection = build_workspace_configuration_projection(workspace, strict=strict)
    snapshot = _read_snapshot_metadata(workspace)
    return {**snapshot, **projection}


def read_workspace_configuration_from_directory(
    target_directory: str | Path,
) -> dict[str, Any]:
    target = Path(target_directory).expanduser().resolve()
    workspace = load_workspace(target, read_only=True)
    if workspace is None:
        raise WorkspaceLifecycleError("workspace_missing", f"Workspace not found: {target}")
    return read_workspace_configuration(workspace)


def _read_snapshot_metadata(workspace: Any) -> dict[str, Any]:
    try:
        snapshot = open_workspace_snapshot(workspace)
    except EngineeringSnapshotError as exc:
        raise WorkspaceLifecycleError(exc.code, str(exc)) from exc
    return {
        "workspaceId": snapshot["workspaceId"],
        "workspaceRevision": snapshot["workspaceRevision"],
    }
