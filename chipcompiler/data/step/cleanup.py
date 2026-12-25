"""Remove only the analysis and checklist files owned by a workspace step."""

from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.utility.path import optional_path

if TYPE_CHECKING:
    from chipcompiler.data.workspace.models import WorkspaceStep


def validated_step_subdir(subdir: Path | str | None, step_root: Path | None) -> Path | None:
    """Accept only a real directory directly under the configured step root."""
    path = optional_path(subdir)
    if path is None or path.is_symlink() or not path.is_dir():
        return None
    if step_root is not None and path.parent.resolve() != step_root.resolve():
        return None
    return path


def unlink_owned_file(path: Path | str | None, *, expected_parent: Path | None = None) -> None:
    """Unlink a regular file without following a linked file or parent directory."""
    target = optional_path(path)
    if target is None or target.is_symlink() or target.parent.is_symlink():
        return
    if expected_parent is not None and (
        expected_parent.is_symlink()
        or not expected_parent.is_dir()
        or target.parent.resolve() != expected_parent.resolve()
    ):
        return
    if target.is_file():
        target.unlink()


def discard_step_analysis_and_checklist(step: "WorkspaceStep") -> None:
    step_root = optional_path(getattr(step, "directory", None))
    if step_root is not None and step_root.is_symlink():
        return

    analysis = getattr(step, "analysis", None)
    analysis_dir = validated_step_subdir(getattr(analysis, "dir", None), step_root)
    if analysis_dir is not None and is_dataclass(analysis):
        paths = {
            value
            for field in fields(analysis)
            if field.name != "dir" and isinstance(value := getattr(analysis, field.name), Path)
        }
        for path in paths:
            unlink_owned_file(path, expected_parent=analysis_dir)

    checklist = optional_path(getattr(getattr(step, "checklist", None), "path", None))
    if checklist is None and step_root is not None:
        checklist = step_root / CHECKLIST_FILENAME
    unlink_owned_file(checklist, expected_parent=step_root)
