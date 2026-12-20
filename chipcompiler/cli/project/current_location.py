import os
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.project.records.manifest import (
    CONFIG_FILENAME,
    MANIFEST_FILENAME,
    ManifestError,
    load_manifest,
)


@dataclass(frozen=True)
class CurrentLocation:
    project: str | None
    workspace: str | None


def _project_marker(root: Path) -> bool:
    return any(os.path.lexists(root / name) for name in (MANIFEST_FILENAME, CONFIG_FILENAME))


def _workspace_marker(root: Path) -> bool:
    return any(
        os.path.lexists(root / "home" / name)
        for name in ("flow.json", "params.toml", "engineering-snapshot.json")
    )


def _declared_workspace(project: Path, current: Path, *, blocking: bool = True) -> str | None:
    try:
        manifest = load_manifest(str(project), blocking=blocking)
    except ManifestError:
        return None
    matches = (
        entry for entry in manifest.workspaces if current.is_relative_to(entry.workspace_path)
    )
    match = max(
        matches,
        key=lambda entry: (len(Path(entry.workspace_path).parts), entry.status != "archived"),
        default=None,
    )
    return match.workspace_id if match else None


def _marked_workspace(current: Path, project: Path | None) -> Path | None:
    for ancestor in (current, *current.parents):
        if ancestor == project:
            break
        if _workspace_marker(ancestor):
            return ancestor
    return None


def _is_manifest_project(root: Path) -> bool:
    return os.path.lexists(root / MANIFEST_FILENAME)


def _infer_project_workspace(root: Path, current: Path, *, blocking: bool = True) -> str | None:
    declared = _declared_workspace(root, current, blocking=blocking)
    if declared is not None:
        return declared
    if _is_manifest_project(root):
        return None
    marked = _marked_workspace(current, root) if current.is_relative_to(root) else None
    return str(marked) if marked is not None else None


def resolve_current_location(
    project: str | None,
    workspace: str | None,
    *,
    workspace_supported: bool,
    blocking: bool = True,
) -> CurrentLocation:
    infer_workspace = workspace_supported and workspace is None
    if project is not None:
        if not infer_workspace:
            return CurrentLocation(project, workspace)
        current = Path.cwd().resolve()
        root = Path(os.path.realpath(project))
        inferred = _infer_project_workspace(root, current, blocking=blocking)
        return CurrentLocation(project, inferred if inferred is not None else workspace)
    current = Path.cwd().resolve()
    if _project_marker(current):
        return CurrentLocation(None, workspace)
    root = next((parent for parent in current.parents if _project_marker(parent)), None)
    if root is not None:
        inferred = (
            _infer_project_workspace(root, current, blocking=blocking) if infer_workspace else None
        )
        return CurrentLocation(str(root), inferred if inferred is not None else workspace)
    if workspace_supported:
        marked = _marked_workspace(current, None)
        if marked is not None:
            if workspace is None or (
                os.path.isabs(workspace) and Path(os.path.realpath(workspace)) == current
            ):
                return CurrentLocation(str(marked.parent), str(marked))
            return CurrentLocation(str(marked.parent), workspace)
    return CurrentLocation(None, workspace)
