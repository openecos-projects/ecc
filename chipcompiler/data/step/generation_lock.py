"""Lower-layer Generation path validation, ``dir_fd`` traversal, and cross-process store locking.

Lives in ``chipcompiler.data`` with ZERO imports from ``chipcompiler.engine``, ``cli``,
``project``, or ``analysis``.
"""

from __future__ import annotations

import errno
import fcntl
import os
import stat
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NoReturn

from chipcompiler.diagnostics.model import WorkspaceError

MANIFEST_NAME = "artifact-manifest.v1.json"
HEAD_NAME = "head.json"
STORE_LOCK_NAME = ".store.lock"

_THREAD_FLOCK_DEPTH = threading.local()


def validate_single_component(
    value: object,
    *,
    label: str = "identifier",
    forbid_dot_prefix: bool = False,
    forbidden_names: Sequence[str] = (),
    max_length: int = 128,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "auth_security",
) -> str:
    """Require *value* to be a single safe path component with no traversal or separators."""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > max_length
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


def rmtree_in_dir_fd(
    parent_fd: int,
    name: str,
    *,
    expected_parent_path: Path | None = None,
    missing_ok: bool = False,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    """Recursively delete directory *name* strictly inside *parent_fd* without following symlinks
    or re-resolving pathnames (R12-02).

    When *expected_parent_path* is provided, fences against parent directory replacement right
    before opening and right before final ``rmdir``.
    """
    safe_name = validate_single_component(
        name,
        label="directory entry",
        error_cls=error_cls,
        category="auth_security",
    )
    if expected_parent_path is not None:
        verify_dir_fd_identity(parent_fd, expected_parent_path, error_cls=error_cls)

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

    def _clear_dir_fd(dir_fd: int) -> None:
        for child_name in os.listdir(dir_fd):
            try:
                st = os.lstat(child_name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(st.st_mode):
                try:
                    child_fd = os.open(child_name, dir_flags, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    _raise_dir_open_error(
                        exc,
                        child_name,
                        path_for_lstat=child_name,
                        dir_fd=dir_fd,
                        error_cls=error_cls,
                        category="auth_security",
                    )
                try:
                    _clear_dir_fd(child_fd)
                finally:
                    os.close(child_fd)
                with suppress(FileNotFoundError):
                    os.rmdir(child_name, dir_fd=dir_fd)
            else:
                with suppress(FileNotFoundError):
                    os.unlink(child_name, dir_fd=dir_fd)

    try:
        target_fd = os.open(safe_name, dir_flags, dir_fd=parent_fd)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    except OSError as exc:
        _raise_dir_open_error(
            exc,
            safe_name,
            path_for_lstat=safe_name,
            dir_fd=parent_fd,
            error_cls=error_cls,
            category="auth_security",
        )
    try:
        if expected_parent_path is not None:
            verify_dir_fd_identity(parent_fd, expected_parent_path, error_cls=error_cls)
        _clear_dir_fd(target_fd)
    finally:
        os.close(target_fd)
    if expected_parent_path is not None:
        verify_dir_fd_identity(parent_fd, expected_parent_path, error_cls=error_cls)
    try:
        os.rmdir(safe_name, dir_fd=parent_fd)
    except FileNotFoundError:
        if not missing_ok:
            raise


@contextmanager
def generation_store_lock(
    generations_root: Path | None,
    *,
    create: bool = True,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> Iterator[int | None]:
    """Reentrant-safe cross-process POSIX flock opened relative to a validated ``dir_fd`` (R10-01).

    Keeps the validated ``gen_fd`` open for the entire locked critical section and yields it so
    callers can execute ``dir_fd``-anchored mutations and identity fencing without re-resolving
    the ``.generations`` pathname (R11-02).
    """
    if generations_root is None:
        yield None
        return
    if generations_root.is_symlink():
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Generations root is a symlink: {generations_root}",
            category="contract",
        )
    if not create and not generations_root.exists():
        yield None
        return
    try:
        gen_fd = open_dir_nofollow(
            generations_root.parent,
            (generations_root.name,),
            create=create,
            error_cls=error_cls,
            category="contract",
        )
    except FileNotFoundError:
        if not create:
            yield None
            return
        raise
    gen_st = os.fstat(gen_fd)
    lock_key = (gen_st.st_dev, gen_st.st_ino)
    depths: dict[tuple[int, int], tuple[int, int]] | None = getattr(
        _THREAD_FLOCK_DEPTH, "depths", None
    )
    if depths is None:
        depths = {}
        _THREAD_FLOCK_DEPTH.depths = depths
    existing = depths.get(lock_key)
    if existing is not None:
        depth, active_fd = existing
        os.close(gen_fd)
        depths[lock_key] = (depth + 1, active_fd)
        try:
            yield active_fd
        finally:
            depths[lock_key] = (depth, active_fd)
        return

    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        lock_fd = os.open(STORE_LOCK_NAME, flags, 0o600, dir_fd=gen_fd)
    except OSError as exc:
        os.close(gen_fd)
        if exc.errno == errno.ELOOP:
            raise error_cls(
                "artifact.symlink_forbidden",
                f"Generation store lock is a symlink: {generations_root / STORE_LOCK_NAME}",
                category="contract",
            ) from exc
        raise

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        depths[lock_key] = (1, gen_fd)
        try:
            yield gen_fd
        finally:
            depths.pop(lock_key, None)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
            os.close(gen_fd)
