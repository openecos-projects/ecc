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

from chipcompiler.data.step.generation_tree import rmtree_in_dir_fd, snapshot_tree_inodes
from chipcompiler.diagnostics.model import WorkspaceError

__all__ = [
    "HEAD_NAME",
    "MANIFEST_NAME",
    "STEP_LOCKS_DIR_NAME",
    "STEP_STORE_LOCK_NAME",
    "STORE_LOCK_NAME",
    "cross_process_file_lock",
    "ensure_subdir_nofollow",
    "generation_store_lock",
    "normalize_artifact_relpath",
    "open_dir_nofollow",
    "rmtree_in_dir_fd",
    "snapshot_tree_inodes",
    "validate_single_component",
    "verify_dir_fd_identity",
]

MANIFEST_NAME = "artifact-manifest.v1.json"
HEAD_NAME = "head.json"
STORE_LOCK_NAME = ".store.lock"
STEP_STORE_LOCK_NAME = ".generations.lock"
STEP_LOCKS_DIR_NAME = ".step_locks"

_THREAD_FLOCK_DEPTH = threading.local()
_INODE_LOCKS_GUARD = threading.Lock()
_INODE_LOCKS: dict[tuple[int, int, int], threading.RLock] = {}


def _reset_locks_after_fork() -> None:
    """Clear inherited thread-local lock depths & process locks in forked children (R14-F08)."""
    global _INODE_LOCKS_GUARD, _INODE_LOCKS, _THREAD_FLOCK_DEPTH
    _INODE_LOCKS_GUARD = threading.Lock()
    _INODE_LOCKS = {}
    _THREAD_FLOCK_DEPTH = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_locks_after_fork)


def _inode_rlock(lock_key: tuple[int, int]) -> threading.RLock:
    pid_key = (os.getpid(), lock_key[0], lock_key[1])
    with _INODE_LOCKS_GUARD:
        lock = _INODE_LOCKS.get(pid_key)
        if lock is None:
            lock = threading.RLock()
            _INODE_LOCKS[pid_key] = lock
        return lock


def _current_thread_depths() -> dict[tuple[int, int], tuple[int, int | None]]:
    cur_pid = os.getpid()
    if getattr(_THREAD_FLOCK_DEPTH, "pid", None) != cur_pid:
        _THREAD_FLOCK_DEPTH.pid = cur_pid
        _THREAD_FLOCK_DEPTH.depths = {}
    depths: dict[tuple[int, int], tuple[int, int | None]] = _THREAD_FLOCK_DEPTH.depths
    return depths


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


@contextmanager
def cross_process_file_lock(
    lock_dir: Path,
    lock_name: str,
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> Iterator[None]:
    """Fork-safe reentrant cross-process POSIX ``flock`` + per-inode thread lock (R14-F06/F08)."""
    dir_fd = open_dir_nofollow(
        lock_dir.parent,
        (lock_dir.name,),
        create=False,
        error_cls=error_cls,
        category="contract",
    )
    lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        lock_fd = os.open(lock_name, lock_flags, 0o600, dir_fd=dir_fd)
    except OSError as exc:
        os.close(dir_fd)
        if exc.errno == errno.ELOOP:
            raise error_cls(
                "artifact.symlink_forbidden",
                f"Lock file is a symlink: {lock_dir / lock_name}",
                category="contract",
            ) from exc
        raise
    lock_st = os.fstat(lock_fd)
    lock_key = (lock_st.st_dev, lock_st.st_ino)
    depths = _current_thread_depths()
    owner_pid = os.getpid()
    existing = depths.get(lock_key)
    if existing is not None:
        depth, active_fd = existing
        os.close(lock_fd)
        os.close(dir_fd)
        depths[lock_key] = (depth + 1, active_fd)
        try:
            yield
        finally:
            if os.getpid() == owner_pid:
                depths[lock_key] = (depth, active_fd)
        return
    inode_lock = _inode_rlock(lock_key)
    inode_lock.acquire()
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        depths[lock_key] = (1, None)
        try:
            yield
        finally:
            # R15-05: A forked child unwinding an inherited context MUST NOT call LOCK_UN on the
            # shared open-file description (closing its duplicate FD preserves parent's flock).
            if os.getpid() == owner_pid:
                depths.pop(lock_key, None)
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        if os.getpid() == owner_pid:
            inode_lock.release()
        os.close(lock_fd)
        os.close(dir_fd)


def _open_step_lock_fd(
    step_dir: Path,
    *,
    create: bool,
    error_cls: type[WorkspaceError],
) -> tuple[int, int] | None:
    """Open stable lock file for *step_dir*: ``<ws>/home/.step_locks/<step>.lock`` when
    workspace ``home/`` exists (serializing even missing step dirs — R14-F08), else
    ``<step_dir>/.generations.lock``.
    """
    ws_dir = step_dir.parent
    home_dir = ws_dir / "home"
    lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if home_dir.is_dir() and not home_dir.is_symlink() and step_dir.name not in {"", ".", ".."}:
        parent_fd = open_dir_nofollow(
            ws_dir,
            ("home", STEP_LOCKS_DIR_NAME),
            create=True,
            error_cls=error_cls,
            category="contract",
        )
        lock_name = f"{step_dir.name}.lock"
        lock_path = home_dir / STEP_LOCKS_DIR_NAME / lock_name
    else:
        if not create and not step_dir.exists():
            return None
        if create and not ws_dir.exists():
            ws_dir.mkdir(parents=True, exist_ok=True)
        try:
            parent_fd = open_dir_nofollow(
                ws_dir,
                (step_dir.name,),
                create=create,
                error_cls=error_cls,
                category="contract",
            )
        except FileNotFoundError:
            if not create:
                return None
            raise
        lock_name = STEP_STORE_LOCK_NAME
        lock_path = step_dir / STEP_STORE_LOCK_NAME
    try:
        lock_fd = os.open(lock_name, lock_flags, 0o600, dir_fd=parent_fd)
    except OSError as exc:
        os.close(parent_fd)
        if exc.errno == errno.ELOOP:
            raise error_cls(
                "artifact.symlink_forbidden",
                f"Generation store lock is a symlink: {lock_path}",
                category="contract",
            ) from exc
        raise
    return parent_fd, lock_fd


@contextmanager
def generation_store_lock(
    generations_root: Path | None,
    *,
    create: bool = True,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> Iterator[int | None]:
    """Fork-safe reentrant cross-process POSIX flock + per-inode thread lock (R13-08 / R14-F08)."""
    if generations_root is None:
        yield None
        return
    if generations_root.is_symlink():
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Generations root is a symlink: {generations_root}",
            category="contract",
        )
    step_dir = generations_root.parent
    if step_dir.is_symlink():
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Step directory is a symlink: {step_dir}",
            category="contract",
        )
    opened = _open_step_lock_fd(step_dir, create=create, error_cls=error_cls)
    if opened is None:
        yield None
        return
    parent_fd, lock_fd = opened
    lock_st = os.fstat(lock_fd)
    lock_key = (lock_st.st_dev, lock_st.st_ino)
    depths = _current_thread_depths()

    def _open_gen_fd() -> int | None:
        if generations_root.is_symlink():
            raise error_cls(
                "artifact.symlink_forbidden",
                f"Generations root is a symlink: {generations_root}",
                category="contract",
            )
        if step_dir.is_symlink():
            raise error_cls(
                "artifact.symlink_forbidden",
                f"Step directory is a symlink: {step_dir}",
                category="contract",
            )
        if not create and not generations_root.exists():
            return None
        if create and not step_dir.parent.exists():
            step_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            return open_dir_nofollow(
                step_dir.parent,
                (step_dir.name, generations_root.name),
                create=create,
                error_cls=error_cls,
                category="contract",
            )
        except FileNotFoundError:
            if create:
                raise
            return None

    owner_pid = os.getpid()
    existing = depths.get(lock_key)
    if existing is not None:
        depth, active_gen_fd = existing
        os.close(lock_fd)
        os.close(parent_fd)
        inner_gen_fd = _open_gen_fd() if active_gen_fd is None else None
        yielded_fd = inner_gen_fd if inner_gen_fd is not None else active_gen_fd
        depths[lock_key] = (depth + 1, yielded_fd)
        try:
            yield yielded_fd
        finally:
            if os.getpid() == owner_pid:
                depths[lock_key] = (depth, active_gen_fd)
            if inner_gen_fd is not None:
                os.close(inner_gen_fd)
        return

    inode_lock = _inode_rlock(lock_key)
    inode_lock.acquire()
    gen_fd: int | None = None
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            gen_fd = _open_gen_fd()
            depths[lock_key] = (1, gen_fd)
            try:
                yield gen_fd
            finally:
                if os.getpid() == owner_pid:
                    depths.pop(lock_key, None)
        finally:
            if gen_fd is not None:
                os.close(gen_fd)
            # R15-05: Never unlock the parent's shared kernel flock when a forked child unwinds.
            if os.getpid() == owner_pid:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        if os.getpid() == owner_pid:
            inode_lock.release()
        os.close(lock_fd)
        os.close(parent_fd)
