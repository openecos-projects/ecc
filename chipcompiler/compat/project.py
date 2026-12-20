"""Load workspace execution services only for a Python workspace creation request."""

from pathlib import Path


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
    from chipcompiler.engine.workspace.project import create_project_workspace as create

    return create(
        project_dir,
        target_directory,
        spec,
        bindings,
        command_id=command_id,
        workspace_id=workspace_id,
        name=name,
        source_workspace_id=source_workspace_id,
        expected_project_id=expected_project_id,
        now=now,
    )
