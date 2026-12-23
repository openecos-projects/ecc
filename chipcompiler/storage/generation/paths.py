"""Generation names and descriptor-relative path validation."""

from functools import partial
from pathlib import Path

from chipcompiler.data.artifacts.manifest import HEAD_NAME as HEAD_NAME
from chipcompiler.data.artifacts.manifest import MANIFEST_NAME as MANIFEST_NAME
from chipcompiler.data.artifacts.manifest import (
    normalize_artifact_relpath as normalize_artifact_relpath,
)
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.utility import directory
from chipcompiler.utility.directory import _raise_dir_open_error as _raise_dir_open_error

# Generation callers can override the workspace error with their more specific
# commit or verification error while sharing the same descriptor checks.
ensure_subdir_nofollow = partial(directory.ensure_subdir_nofollow, error_cls=WorkspaceError)
open_dir_nofollow = partial(directory.open_dir_nofollow, error_cls=WorkspaceError)
validate_single_component = partial(directory.validate_single_component, error_cls=WorkspaceError)
verify_dir_fd_identity = partial(directory.verify_dir_fd_identity, error_cls=WorkspaceError)


def ensure_no_symlink_components(
    root: Path,
    rel_posix: str,
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "auth_security",
) -> Path:
    """Reject symlinks on *root* or any intermediate/leaf component along *rel_posix*."""
    if root.is_symlink():
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Generation root is a symlink: {root}",
            category=category,
        )
    cur = root
    for part in rel_posix.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise error_cls(
                "artifact.symlink_forbidden",
                f"Symlink forbidden in artifact path: {rel_posix}",
                category=category,
            )
    return cur
