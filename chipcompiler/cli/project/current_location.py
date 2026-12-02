import os
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.project.manifest import (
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


def _declared_workspace(project: Path, current: Path) -> str | None:
    try:
        manifest = load_manifest(str(project))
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


def resolve_current_location(
    project: str | None, workspace: str | None, *, workspace_supported: bool
) -> CurrentLocation:
    infer_workspace = workspace_supported and workspace is None
    if project is not None and not infer_workspace:
        return CurrentLocation(project, workspace)
    current = Path.cwd().resolve()
    if project is not None:
        root = Path(os.path.realpath(project))
        declared = _declared_workspace(root, current)
        if declared is not None:
            return CurrentLocation(project, declared)
        marked = _marked_workspace(current, root) if current.is_relative_to(root) else None
        return CurrentLocation(project, str(marked) if marked else workspace)
    if _project_marker(current):
        return CurrentLocation(project, workspace)
    root = next((parent for parent in current.parents if _project_marker(parent)), None)
    if not infer_workspace:
        return CurrentLocation(str(root) if root else None, workspace)
    declared = _declared_workspace(root, current) if root else None
    if root and declared is not None:
        return CurrentLocation(str(root), declared)
    marked = _marked_workspace(current, root)
    if marked:
        return CurrentLocation(str(root or marked.parent), str(marked))
    return CurrentLocation(str(root) if root else None, workspace)
