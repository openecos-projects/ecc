"""Canonical locations for explicitly placed managed workspaces."""

import os
from pathlib import Path

from chipcompiler.cli.core.types import CommandResult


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


# A path component holds 255 bytes on the usual file systems; the lock and
# staging files created beside a workspace add a prefix and a suffix to its name.
MAX_WORKSPACE_NAME_BYTES = 200


def _workspace_name_too_long(workspace_name: str) -> bool:
    return len(os.fsencode(workspace_name)) > MAX_WORKSPACE_NAME_BYTES


def invalid_workspace_name(workspace_name: str) -> bool:
    return (
        not workspace_name
        or os.path.isabs(workspace_name)
        or "/" in workspace_name
        or (os.sep != "/" and os.sep in workspace_name)
        or workspace_name in (".", "..")
        or _workspace_name_too_long(workspace_name)
    )


def invalid_workspace_reason(workspace_name: str) -> str:
    """Why :func:`invalid_workspace_name` refuses *workspace_name*."""
    if workspace_name and _workspace_name_too_long(workspace_name):
        return (
            f"workspace name is {len(os.fsencode(workspace_name))} bytes long; "
            f"at most {MAX_WORKSPACE_NAME_BYTES} are allowed"
        )
    return "workspace must be a single path segment inside the project"


def invalid_workspace_selection(workspace_name: str) -> str:
    """The selection error (``kind: reason``) for a name the selector refuses."""
    if workspace_name and _workspace_name_too_long(workspace_name):
        return f"invalid_workspace: {invalid_workspace_reason(workspace_name)}"
    return f"invalid_workspace: {workspace_name!r} is not a single workspace name"


def _find_workspace_entry(manifest, workspace_name: str | None):
    """The declared workspace for a workspace name; auto-select one active entry."""
    if workspace_name is not None:
        return manifest.find_workspace(workspace_name)
    active = manifest.active_workspaces()
    return active[0] if len(active) == 1 else None


def resolve_manifest_run_target(command_input, ctx):
    """Resolve (run_dir, run_name, registered, warnings) for virgin/manifest projects.

    Returns a CommandResult error instead when the run cannot start:
    manifest_invalid, workspace_required, or invalid_workspace.
    """
    from chipcompiler.cli.core.records import error_record
    from chipcompiler.project.manifest import load_manifest

    project_dir = ctx.project_dir
    workspace_name = ctx.run_id
    explicit_path = ctx.run_dir if ctx.workspace_path_explicit else None

    if ctx.project_state == "virgin":
        run_name = workspace_name or "default"
        if invalid_workspace_name(run_name):
            return CommandResult.err(
                [
                    error_record(
                        "invalid_workspace",
                        workspace_id=run_name,
                        reason=invalid_workspace_reason(run_name),
                    )
                ]
            )
        return (explicit_path or os.path.join(project_dir, run_name), run_name, False, [])

    if ctx.manifest_error and ctx.manifest_error.startswith("manifest_invalid"):
        return CommandResult.err([error_record("manifest_invalid", reason=ctx.manifest_error)])

    blocking = not bool(getattr(ctx, "no_wait", False))
    manifest = (
        load_manifest(project_dir) if blocking else load_manifest(project_dir, blocking=False)
    )
    match = _find_workspace_entry(manifest, workspace_name)
    if match is None and workspace_name is None:
        active = manifest.active_workspaces()
        if active:
            ids = ", ".join(w.workspace_id for w in active)
            return CommandResult.err(
                [error_record("workspace_required", reason=f"declared workspaces: {ids}")]
            )
        return (os.path.join(project_dir, "default"), "default", False, [])

    if match is not None:
        if explicit_path is not None and os.path.realpath(match.workspace_path) != os.path.realpath(
            explicit_path
        ):
            return CommandResult.err(
                [
                    error_record(
                        "workspace_id_conflict",
                        workspace_id=workspace_name,
                        workspace=explicit_path,
                        reason=f"workspace is already declared at {match.workspace_path}",
                    )
                ]
            )
        return (match.workspace_path, match.workspace_id, True, [])

    if invalid_workspace_name(workspace_name):
        return CommandResult.err(
            [
                error_record(
                    "invalid_workspace",
                    workspace_id=workspace_name,
                    reason=invalid_workspace_reason(workspace_name),
                )
            ]
        )
    # An undeclared id that canonically lands on a DECLARED workspace's
    # path would operate that workspace under an alias the document never
    # spelled — bypassing its registration and runtime-process tracking
    # (live state comes from runtime_processes plus home/flow.json, not
    # from a workspaces[].status write-back). Refuse and name the declared
    # selector instead.
    candidate_path = explicit_path or os.path.join(project_dir, workspace_name)
    candidate_real = os.path.realpath(candidate_path)
    for workspace in manifest.workspaces:
        if os.path.realpath(workspace.workspace_path) == candidate_real:
            return CommandResult.err(
                [
                    error_record(
                        "workspace_not_declared",
                        workspace_id=workspace_name,
                        reason=f"workspace {workspace_name!r} is not declared in project.json; "
                        f"the workspace at that path is declared as {workspace.workspace_id!r}",
                    )
                ]
            )
    return (candidate_path, workspace_name, False, [])
