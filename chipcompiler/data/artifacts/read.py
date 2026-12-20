"""Bounded reads of persisted workspace reports."""

from pathlib import Path

from chipcompiler.utility.bounded_json import BoundedJsonObject, read_bounded_json_object

ENGINEERING_SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024
CHECKLIST_READ_MAX_BYTES = 1024 * 1024


def read_workspace_artifact(root: Path, path: Path, max_bytes: int) -> BoundedJsonObject:
    try:
        if not path.resolve().is_relative_to(root.resolve()):
            return BoundedJsonObject("invalid", None)
        return read_bounded_json_object(path, max_bytes)
    except (OSError, RuntimeError, ValueError, OverflowError):
        return BoundedJsonObject("invalid", None)
