"""Generation names and descriptor-relative path validation."""

from functools import partial
from pathlib import Path

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.utility import directory
from chipcompiler.utility.directory import _raise_dir_open_error as _raise_dir_open_error

# Generation callers can override the workspace error with their more specific
# commit or verification error while sharing the same descriptor checks.
ensure_subdir_nofollow = partial(directory.ensure_subdir_nofollow, error_cls=WorkspaceError)
open_dir_nofollow = partial(directory.open_dir_nofollow, error_cls=WorkspaceError)
validate_single_component = partial(directory.validate_single_component, error_cls=WorkspaceError)
verify_dir_fd_identity = partial(directory.verify_dir_fd_identity, error_cls=WorkspaceError)

MANIFEST_NAME = "artifact-manifest.v1.json"
HEAD_NAME = "head.json"


def normalize_artifact_relpath(relative_path: str) -> str:
    """Normalize a relative artifact path while preserving dot-prefixed filenames (R8-05)."""
    if not isinstance(relative_path, str) or "\x00" in relative_path:
        raise WorkspaceError(
            "artifact.path_traversal",
            f"Artifact path must be a valid relative string: {relative_path!r}",
            category="auth_security",
        )
    raw = relative_path.replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.startswith("/"):
        raise WorkspaceError(
            "artifact.path_traversal",
            f"Artifact path must be relative and non-empty: {relative_path!r}",
            category="auth_security",
        )
    parts = [part for part in raw.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        raise WorkspaceError(
            "artifact.path_traversal",
            f"Artifact path escapes generation root: {relative_path!r}",
            category="auth_security",
        )
    return "/".join(parts)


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
