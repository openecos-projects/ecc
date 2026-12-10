"""Canonical locations for explicitly placed managed workspaces."""

import os
from pathlib import Path


class WorkspacePathError(ValueError):
    """A user-supplied workspace directory cannot be used safely."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code


def _resolve_location(path: str | Path) -> Path:
    location = Path(path)
    try:
        # Allow new directories, but reject other resolution failures.
        try:
            return location.resolve(strict=True)
        except FileNotFoundError:
            return location.resolve()
    except (OSError, RuntimeError) as exc:
        raise WorkspacePathError(
            "workspace_path_unsafe", f"workspace path cannot be resolved: {path}"
        ) from exc


def canonical_explicit_workspace_path(path: str, project_dir: str) -> str:
    """Validate and canonicalize a complete workspace directory path."""
    if not os.path.isabs(path):
        raise WorkspacePathError(
            "workspace_path_not_absolute",
            "workspace path must name the complete absolute workspace directory",
        )

    canonical = str(_resolve_location(path))
    project = os.path.realpath(project_dir)
    legacy_runs = os.path.realpath(os.path.join(project_dir, "runs"))
    if canonical in (project, legacy_runs):
        raise WorkspacePathError(
            "workspace_path_unsafe",
            "workspace path must not be the project or legacy runs directory",
        )

    try:
        project_is_within_workspace = os.path.commonpath((canonical, project)) == canonical
    except ValueError:
        project_is_within_workspace = False
    if project_is_within_workspace:
        raise WorkspacePathError(
            "workspace_path_unsafe",
            "workspace path must not contain the project directory",
        )

    if not os.path.lexists(canonical) and not os.path.isdir(os.path.dirname(canonical)):
        raise WorkspacePathError(
            "workspace_path_unsafe",
            "the workspace parent directory must already exist",
        )
    return canonical


def validate_new_workspace_location(path: str, project_dir: str, registered_paths=()) -> None:
    """Keep new managed workspaces independent of project inputs and each other."""
    target = _resolve_location(path)
    project = _resolve_location(project_dir)
    if target.is_relative_to(project) and target.parent != project:
        raise WorkspacePathError(
            "workspace_path_unsafe",
            "a project-local workspace must be a direct child of the project directory",
        )
    if target.parent == project and target.name in {"rtl", "constraints", "experiments", "runs"}:
        raise WorkspacePathError(
            "workspace_path_unsafe", "workspace path is reserved for project resources"
        )
    for registered in registered_paths:
        existing = _resolve_location(project / registered)
        if target != existing and (
            target.is_relative_to(existing) or existing.is_relative_to(target)
        ):
            raise WorkspacePathError(
                "workspace_path_unsafe", "workspace directories must not overlap"
            )


def workspace_replacement_error(project_dir: str, path: str) -> str | None:
    from chipcompiler.project.manifest import ManifestError, load_manifest

    try:
        nested = load_manifest(project_dir).nested_workspace(path)
    except ManifestError as exc:
        return str(exc)
    if nested is not None:
        return f"Directory contains registered workspace {nested.workspace_id!r}"
    return None
