"""Reentrant inode, step and generation locks."""

import errno
import fcntl
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.paths import (
    HEAD_NAME,
    MANIFEST_NAME,
    ensure_subdir_nofollow,
    normalize_artifact_relpath,
    open_dir_nofollow,
    validate_single_component,
    verify_dir_fd_identity,
)
from chipcompiler.storage.generation.paths import _raise_dir_open_error as _raise_dir_open_error
from chipcompiler.storage.generation.paths import (
    ensure_no_symlink_components as ensure_no_symlink_components,
)
from chipcompiler.storage.generation.tree import rmtree_in_dir_fd, snapshot_tree_inodes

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
    "thread_lock",
    "validate_single_component",
    "verify_dir_fd_identity",
]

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


@contextmanager
def thread_lock(lock: threading.RLock, *, blocking: bool) -> Iterator[None]:
    owner = os.getpid()
    if not lock.acquire(blocking=blocking):
        raise BlockingIOError("Storage lock is busy")
    try:
        yield
    finally:
        if os.getpid() == owner:
            lock.release()


@contextmanager
def _exclusive_file_lock(
    parent_fd: int, lock_fd: int, key: tuple[int, int], *, blocking: bool
) -> Iterator[None]:
    owner = os.getpid()
    try:
        with thread_lock(_inode_rlock(key), blocking=blocking):
            fcntl.flock(lock_fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            try:
                yield
            finally:
                # A forked child closing its duplicate must not unlock the parent's flock.
                if os.getpid() == owner:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)
        os.close(parent_fd)


@contextmanager
def cross_process_file_lock(
    lock_dir: Path,
    lock_name: str,
    *,
    blocking: bool = True,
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
    with _exclusive_file_lock(dir_fd, lock_fd, lock_key, blocking=blocking):
        depths[lock_key] = (1, None)
        try:
            yield
        finally:
            if os.getpid() == owner_pid:
                depths.pop(lock_key, None)


def _open_step_lock_fd(
    step_dir: Path,
    *,
    create: bool,
    error_cls: type[WorkspaceError],
) -> tuple[int, int] | None:
    """Open ONE stable lock file ``<ws>/home/.step_locks/<step>.lock`` across the entire lifecycle.

    Closes R21-01: never switches lock file location based on whether ``home/`` or ``step_dir``
    already exists so concurrent writers always synchronize on the exact same lock inode.
    """
    ws_dir = step_dir.parent
    step_name = validate_single_component(
        step_dir.name,
        label="step directory",
        error_cls=error_cls,
        category="contract",
    )
    if not ws_dir.exists():
        if not create:
            return None
        ws_dir.mkdir(parents=True, exist_ok=True)
    parent_fd = open_dir_nofollow(
        ws_dir,
        ("home", STEP_LOCKS_DIR_NAME),
        create=True,
        error_cls=error_cls,
        category="contract",
    )
    lock_name = f"{step_name}.lock"
    lock_path = ws_dir / "home" / STEP_LOCKS_DIR_NAME / lock_name
    lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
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
    blocking: bool = True,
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

    with _exclusive_file_lock(parent_fd, lock_fd, lock_key, blocking=blocking):
        gen_fd = _open_gen_fd()
        depths[lock_key] = (1, gen_fd)
        try:
            yield gen_fd
        finally:
            if os.getpid() == owner_pid:
                depths.pop(lock_key, None)
            if gen_fd is not None:
                os.close(gen_fd)
