"""Generation names and descriptor-relative path validation."""

import errno
import os
import stat
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import NoReturn

from chipcompiler.diagnostics.core.model import WorkspaceError

MANIFEST_NAME = "artifact-manifest.v1.json"
HEAD_NAME = "head.json"


def validate_single_component(
    value: object,
    *,
    label: str = "identifier",
    forbid_dot_prefix: bool = False,
    forbidden_names: Sequence[str] = (),
    max_length: int = 128,
    max_bytes: int = 240,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "auth_security",
) -> str:
    """Require *value* to be a single safe path component with no traversal or separators."""
    try:
        encoded_len = len(value.encode("utf-8")) if isinstance(value, str) else -1
    except UnicodeEncodeError as exc:
        raise error_cls(
            "artifact.path_traversal",
            f"Invalid {label}: contains lone UTF-16 surrogate, got {value!r}",
            category=category,
        ) from exc
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > max_length
        or encoded_len > max_bytes
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or value in {".", ".."}
        or Path(value).name != value
        or (forbid_dot_prefix and value.startswith("."))
        or value in forbidden_names
    ):
        raise error_cls(
            "artifact.path_traversal",
            f"Invalid {label}: expected a single safe path component, got {value!r}",
            category=category,
        )
    return value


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


def _raise_dir_open_error(
    exc: OSError,
    label: str,
    *,
    path_for_lstat: Path | str,
    dir_fd: int | None = None,
    error_cls: type[WorkspaceError],
    category: str,
) -> NoReturn:
    """Classify ELOOP/ENOTDIR from O_DIRECTORY|O_NOFOLLOW (Linux may report ENOTDIR on symlinks)."""
    is_link = exc.errno == errno.ELOOP
    if not is_link and exc.errno == errno.ENOTDIR:
        with suppress(OSError):
            st = os.lstat(path_for_lstat, dir_fd=dir_fd)
            is_link = stat.S_ISLNK(st.st_mode)
    if is_link:
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Directory component is a symlink: {label}",
            category=category,
        ) from exc
    if exc.errno == errno.ENOTDIR:
        raise error_cls(
            "artifact.corrupt_or_stale",
            f"Directory component is not a directory: {label}",
            category="concurrency",
        ) from exc
    raise exc


def verify_dir_fd_identity(
    dir_fd: int,
    expected_path: Path,
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "concurrency",
) -> None:
    """Fence against directory replacement between lock acquisition and mutation (R11-02)."""
    fd_st = os.fstat(dir_fd)
    try:
        path_st = os.lstat(expected_path)
    except FileNotFoundError as exc:
        raise error_cls(
            "workspace.revision_conflict",
            f"Locked directory vanished before mutation: {expected_path}",
            category=category,
        ) from exc
    if stat.S_ISLNK(path_st.st_mode):
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Locked directory was replaced with a symlink: {expected_path}",
            category="auth_security",
        )
    if (path_st.st_dev, path_st.st_ino) != (fd_st.st_dev, fd_st.st_ino):
        raise error_cls(
            "workspace.revision_conflict",
            f"Directory identity changed while lock was held: {expected_path}",
            category=category,
        )


def open_dir_nofollow(
    base_dir: Path,
    parts: Sequence[str] = (),
    *,
    create: bool = False,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "contract",
) -> int:
    """Walk/create every directory component in *base_dir* and *parts* via ``dir_fd`` +
    ``O_NOFOLLOW`` so neither embedded base symlinks nor intermediate symlinks are ever followed
    (R10-01 / R11-02).
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    raw_parts = base_dir.parts
    if base_dir.is_absolute():
        root_anchor = base_dir.anchor or "/"
        base_comps = [p for p in raw_parts[1:] if p not in ("", ".")]
        cur_fd = os.open(root_anchor, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    else:
        base_comps = [p for p in raw_parts if p not in ("", ".")]
        cur_fd = os.open(".", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))

    try:
        for comp in base_comps:
            if comp == "..":
                raise error_cls(
                    "artifact.path_traversal",
                    f"Path traversal forbidden in base directory: {base_dir}",
                    category=category,
                )
            try:
                next_fd = os.open(comp, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(comp, 0o755, dir_fd=cur_fd)
                try:
                    next_fd = os.open(comp, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    _raise_dir_open_error(
                        exc,
                        comp,
                        path_for_lstat=comp,
                        dir_fd=cur_fd,
                        error_cls=error_cls,
                        category=category,
                    )
            except OSError as exc:
                _raise_dir_open_error(
                    exc,
                    comp,
                    path_for_lstat=comp,
                    dir_fd=cur_fd,
                    error_cls=error_cls,
                    category=category,
                )
            os.close(cur_fd)
            cur_fd = next_fd

        for part in parts:
            safe_part = validate_single_component(
                part,
                label="directory component",
                error_cls=error_cls,
                category=category,
            )
            try:
                next_fd = os.open(safe_part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(safe_part, 0o755, dir_fd=cur_fd)
                try:
                    next_fd = os.open(safe_part, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    _raise_dir_open_error(
                        exc,
                        safe_part,
                        path_for_lstat=safe_part,
                        dir_fd=cur_fd,
                        error_cls=error_cls,
                        category=category,
                    )
            except OSError as exc:
                _raise_dir_open_error(
                    exc,
                    safe_part,
                    path_for_lstat=safe_part,
                    dir_fd=cur_fd,
                    error_cls=error_cls,
                    category=category,
                )
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def ensure_subdir_nofollow(
    base_dir: Path,
    parts: Sequence[str],
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "contract",
) -> Path:
    """Ensure every directory component in *parts* under *base_dir* exists without symlinks."""
    fd = open_dir_nofollow(base_dir, parts, create=True, error_cls=error_cls, category=category)
    os.close(fd)
    target = base_dir
    for part in parts:
        target = target / part
    return target
