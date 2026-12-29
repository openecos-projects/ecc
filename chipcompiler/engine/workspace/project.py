"""Create and register a workspace in a single locked transaction."""

import shutil
from pathlib import Path

from chipcompiler.project.manifest_write import update_manifest_locked
from chipcompiler.project.records.locking import manifest_lock
from chipcompiler.project.records.manifest import ManifestError
from chipcompiler.project.registration.manifest import (
    load_project_manifest,
    project_manifest_mutator,
)


def create_project_workspace(
    project_dir: str | Path,
    target_directory: str | Path,
    spec: object,
    bindings: object,
    *,
    command_id: str,
    workspace_id: str | None = None,
    name: str | None = None,
    source_workspace_id: str | None = None,
    expected_project_id: str | None = None,
    now: str | None = None,
):
    from chipcompiler.engine.workspace.lifecycle import _create_workspace_from_spec
    from chipcompiler.utility.workspace_lock import workspace_lock

    project = Path(project_dir).expanduser().resolve()
    target = Path(target_directory).expanduser().resolve()
    try:
        target.relative_to(project)
    except ValueError as exc:
        raise ManifestError("Workspace must be inside the Project root") from exc
    existed = target.exists()
    with workspace_lock(target), manifest_lock(project):
        manifest = load_project_manifest(project)
        if expected_project_id is not None and manifest["project_id"] != expected_project_id:
            raise ManifestError("Project identity does not match")
        try:
            workspace = _create_workspace_from_spec(str(target), spec, bindings, command_id)
            if workspace is None:
                raise ManifestError("Workspace creation returned no Workspace")
            identity = workspace_id or target.name
            mutation = {
                "type": "register_workspace",
                "workspace_id": identity,
                "name": name or identity,
                "workspace_path": str(target),
                "source_workspace_id": source_workspace_id,
                "created_at": now,
                "updated_at": now,
            }
            if not update_manifest_locked(project, project_manifest_mutator(project, mutation)):
                raise ManifestError("Project Manifest update failed")
        except Exception:
            if not existed:
                shutil.rmtree(target, ignore_errors=True)
            raise
    return workspace
