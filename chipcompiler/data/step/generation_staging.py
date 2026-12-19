"""Directory-descriptor (``dir_fd`` + ``O_NOFOLLOW``) safe staging write & copy helpers (R10-01).

Lives in ``chipcompiler.data`` with ZERO imports from ``chipcompiler.engine``, ``cli``,
``project``, or ``analysis``.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path

from chipcompiler.data.step.generation_lock import (
    open_dir_nofollow,
    validate_single_component,
    verify_dir_fd_identity,
)
from chipcompiler.diagnostics.model import WorkspaceError


def _check_existing_leaf_in_dir_fd(
    parent_fd: int,
    leaf: str,
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    try:
        st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Staged target is a symlink: {leaf}",
            category="contract",
        )
    if not stat.S_ISREG(st.st_mode):
        raise error_cls(
            "artifact.unsupported_file_type",
            f"Staged target is not a regular file: {leaf}",
            category="contract",
        )
    if st.st_nlink > 1:
        raise error_cls(
            "artifact.shared_inode_forbidden",
            f"Staged target shares a mutable hardlink (nlink={st.st_nlink}): {leaf}",
            category="contract",
        )


def write_staged_bytes_nofollow(
    staging_dir: Path,
    relative_parts: Sequence[str],
    raw_bytes: bytes,
    *,
    mode: int = 0o644,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    """Write *raw_bytes* into *staging_dir* using ``dir_fd`` + ``O_NOFOLLOW`` + exclusive temp."""
    if not relative_parts:
        raise error_cls(
            "artifact.path_traversal",
            "Staged target relative path must not be empty.",
            category="contract",
        )
    leaf = validate_single_component(
        relative_parts[-1],
        label="staged filename",
        error_cls=error_cls,
        category="contract",
    )
    parent_fd = open_dir_nofollow(
        staging_dir,
        relative_parts[:-1],
        create=True,
        error_cls=error_cls,
        category="contract",
    )
    tmp_name = f".{leaf}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        wfd = os.open(tmp_name, flags, mode, dir_fd=parent_fd)
        try:
            view = memoryview(raw_bytes)
            written = 0
            while written < len(raw_bytes):
                n = os.write(wfd, view[written:])
                if n <= 0:
                    raise OSError("short write while staging artifact")
                written += n
            os.fchmod(wfd, mode)
            os.fsync(wfd)
            dst_st = os.fstat(wfd)
            if dst_st.st_nlink != 1:
                raise error_cls(
                    "artifact.shared_inode_forbidden",
                    f"Staged artifact shares mutable inode: {leaf}",
                    category="contract",
                )
        except Exception:
            os.close(wfd)
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=parent_fd)
            raise
        os.close(wfd)
        _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
        os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def copy_file_to_staging_nofollow(
    staging_dir: Path,
    relative_parts: Sequence[str],
    src_file: Path,
    *,
    mode: int = 0o444,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    """Copy *src_file* into *staging_dir* with strict parent/leaf ``O_NOFOLLOW`` isolation."""
    if not relative_parts:
        raise error_cls(
            "artifact.path_traversal",
            "Staged target relative path must not be empty.",
            category="contract",
        )
    leaf = validate_single_component(
        relative_parts[-1],
        label="staged filename",
        error_cls=error_cls,
        category="contract",
    )
    parent_fd = open_dir_nofollow(
        staging_dir,
        relative_parts[:-1],
        create=True,
        error_cls=error_cls,
        category="contract",
    )
    tmp_name = f".{leaf}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
        src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            rfd = os.open(str(src_file), src_flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise error_cls(
                    "artifact.symlink_forbidden",
                    f"Source file is a symlink: {src_file}",
                    category="contract",
                ) from exc
            raise
        try:
            src_st = os.fstat(rfd)
            if not stat.S_ISREG(src_st.st_mode):
                raise error_cls(
                    "artifact.unsupported_file_type",
                    f"Source artifact is not a regular file: {src_file}",
                    category="contract",
                )
            wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            wfd = os.open(tmp_name, wflags, 0o600, dir_fd=parent_fd)
            try:
                while chunk := os.read(rfd, 1024 * 1024):
                    view = memoryview(chunk)
                    written = 0
                    while written < len(chunk):
                        n = os.write(wfd, view[written:])
                        if n <= 0:
                            raise OSError("short write while staging artifact copy")
                        written += n
                os.fchmod(wfd, mode)
                os.fsync(wfd)
                dst_st = os.fstat(wfd)
                if dst_st.st_ino == src_st.st_ino or dst_st.st_nlink != 1:
                    raise error_cls(
                        "artifact.shared_inode_forbidden",
                        f"Staged output shares mutable inode: {leaf}",
                        category="contract",
                    )
            except Exception:
                os.close(wfd)
                with suppress(OSError):
                    os.unlink(tmp_name, dir_fd=parent_fd)
                raise
            os.close(wfd)
        finally:
            os.close(rfd)
        _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
        os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


_TMPFILE_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.EOPNOTSUPP,
        errno.EINVAL,
        errno.ENOENT,
        errno.EXDEV,
        errno.ENOSYS,
        errno.EACCES,
        errno.EPERM,
        errno.EISDIR,
    }
)


def _write_all_fchmod_fsync(fd: int, raw: bytes, mode: int) -> tuple[int, int]:
    view = memoryview(raw)
    written = 0
    while written < len(raw):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write while persisting json in dir_fd")
        written += n
    os.fchmod(fd, mode)
    os.fsync(fd)
    st = os.fstat(fd)
    return (st.st_dev, st.st_ino)


def write_json_in_dir_fd(
    dir_fd: int,
    filename: str,
    payload: Mapping[str, object],
    *,
    expected_dir_path: Path | None = None,
    pre_replace_check: Callable[[], None] | None = None,
    mode: int = 0o644,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> tuple[int, int]:
    """Atomically write a JSON file directly inside an already-locked ``dir_fd`` (R11-02/R18-02).

    Prefers anonymous Linux ``O_TMPFILE`` so ``fsync`` and ``pre_replace_check`` complete with zero
    directory entries and zero error-path ``os.unlink`` calls; falls back to exclusive ``O_CREAT |
    O_EXCL | O_NOFOLLOW`` when ``O_TMPFILE`` is unavailable. Returns the persisted ``(dev, ino)``.
    """
    safe_name = validate_single_component(
        filename,
        label="json filename",
        error_cls=error_cls,
        category="contract",
    )
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_name = f".{safe_name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"

    o_tmpfile = getattr(os, "O_TMPFILE", 0)
    if o_tmpfile:
        tfd = -1
        try:
            tfd = os.open(".", o_tmpfile | os.O_WRONLY, mode, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno not in _TMPFILE_UNSUPPORTED_ERRNOS:
                raise
            tfd = -1
        if tfd >= 0:
            linked = False
            try:
                tmp_inode = _write_all_fchmod_fsync(tfd, raw, mode)
                if expected_dir_path is not None:
                    verify_dir_fd_identity(dir_fd, expected_dir_path, error_cls=error_cls)
                if pre_replace_check is not None:
                    pre_replace_check()
                try:
                    os.link(
                        f"/proc/self/fd/{tfd}",
                        tmp_name,
                        dst_dir_fd=dir_fd,
                        follow_symlinks=True,
                    )
                    linked = True
                except OSError as exc:
                    if exc.errno not in _TMPFILE_UNSUPPORTED_ERRNOS:
                        raise
            finally:
                os.close(tfd)
            if linked:
                os.replace(tmp_name, safe_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                os.fsync(dir_fd)
                return tmp_inode

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    wfd = os.open(tmp_name, flags, mode, dir_fd=dir_fd)
    tmp_st = os.fstat(wfd)
    tmp_inode = (tmp_st.st_dev, tmp_st.st_ino)

    def _cleanup_owned_tmp() -> None:
        with suppress(OSError):
            st = os.lstat(tmp_name, dir_fd=dir_fd)
            if not stat.S_ISLNK(st.st_mode) and (st.st_dev, st.st_ino) == tmp_inode:
                os.unlink(tmp_name, dir_fd=dir_fd)

    try:
        tmp_inode = _write_all_fchmod_fsync(wfd, raw, mode)
    except Exception:
        os.close(wfd)
        _cleanup_owned_tmp()
        raise
    os.close(wfd)
    try:
        if expected_dir_path is not None:
            verify_dir_fd_identity(dir_fd, expected_dir_path, error_cls=error_cls)
        if pre_replace_check is not None:
            pre_replace_check()
    except Exception:
        _cleanup_owned_tmp()
        raise
    os.replace(tmp_name, safe_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    os.fsync(dir_fd)
    return tmp_inode
