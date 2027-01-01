"""Read the configuration projection at a committed workspace revision."""

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from chipcompiler.data.config_params.common import ParamSchema
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.sizer import check_workspace_rc
from chipcompiler.engine.flow.compatibility import historical_flow_hint, migration_hint
from chipcompiler.engine.snapshot.store import EngineeringSnapshotError, open_workspace_snapshot
from chipcompiler.engine.workspace.projection import build_workspace_configuration_projection
from chipcompiler.storage.workspace import load_workspace
from chipcompiler.utility.json import JsonReadError


def require_editable_flow(
    records: Iterable[Mapping[str, object]], step_id: str | None = None
) -> None:
    if hint := migration_hint(step_id or "") or historical_flow_hint(records):
        raise WorkspaceLifecycleError("retired_flow_step", hint)


def check_placeopt_configuration(workspace: Any, changes: list[tuple[ParamSchema, object]]) -> None:
    """Validate placement and optimization changes before committing the edit."""
    try:
        check_workspace_rc(workspace.config.get("optimization"), changes, require_active=False)
        if any(
            target.config_key in {"placeopt", "optimization"}
            for schema, _ in changes
            for target in schema.config_targets
        ):
            from chipcompiler.tools.ecc_placeopt.config import (
                validate_workspace_placement_parameters,
            )

            validate_workspace_placement_parameters(workspace)
    except (OSError, ValueError, JsonReadError) as exc:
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
