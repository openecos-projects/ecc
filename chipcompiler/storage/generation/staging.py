"""Descriptor-bound (``dir_fd`` + ``O_NOFOLLOW``) staging write & copy helpers (R10-01/R20-07).

Uses anonymous Linux ``O_TMPFILE`` with zero error-path ``os.unlink``
and post-replace destination inode verification.
"""

import errno
import json
import os
import stat
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.paths import (
    open_dir_nofollow,
    validate_single_component,
    verify_dir_fd_identity,
)
from chipcompiler.storage.generation.reflink import try_ficlone
from chipcompiler.utility.file import default_file_mode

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


def serialize_canonical_json(payload: Mapping[str, object]) -> bytes:
    """Serialize *payload* into canonical sorted UTF-8 JSON bytes."""
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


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


def _write_all_bytes(fd: int, raw: bytes, label: str) -> None:
    view = memoryview(raw)
    written = 0
    while written < len(raw):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(f"short write while staging {label}")
        written += n


def _stream_fd_to_fd(rfd: int, wfd: int, label: str) -> None:
    while chunk := os.read(rfd, 1024 * 1024):
        _write_all_bytes(wfd, chunk, label)


def _seal_and_check_staging_fd(
    wfd: int,
    *,
    mode: int,
    expect_nlink: int,
    src_ino: int | None,
    leaf: str,
    error_cls: type[WorkspaceError],
) -> tuple[int, int]:
    os.fchmod(wfd, mode)
    os.fsync(wfd)
    dst_st = os.fstat(wfd)
    if dst_st.st_nlink != expect_nlink or (src_ino is not None and dst_st.st_ino == src_ino):
        raise error_cls(
            "artifact.shared_inode_forbidden",
            f"Staged artifact shares mutable inode: {leaf}",
            category="contract",
        )
    return (dst_st.st_dev, dst_st.st_ino)


def _stage_to_parent_fd(
    parent_fd: int,
    leaf: str,
    *,
    raw_bytes: bytes | None = None,
    src_fd: int | None = None,
    src_ino: int | None = None,
    mode: int,
    error_cls: type[WorkspaceError],
) -> None:
    """Publish staged bytes/file into *parent_fd*/*leaf* with anonymous ``O_TMPFILE``, zero
    error-path ``os.unlink``, and post-replace destination inode verification (R20-07).
    """
    _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
    tmp_name = f".ecc.tmp.{os.getpid()}.{uuid.uuid4().hex[:12]}"

    def _populate(wfd: int) -> None:
        if src_fd is not None:
            if not try_ficlone(src_fd, wfd):
                _stream_fd_to_fd(src_fd, wfd, leaf)
        else:
            _write_all_bytes(wfd, raw_bytes or b"", leaf)

    def _verify_published_leaf(expected_inode: tuple[int, int]) -> None:
        lst = os.lstat(leaf, dir_fd=parent_fd)
        if (
            stat.S_ISLNK(lst.st_mode)
            or not stat.S_ISREG(lst.st_mode)
            or (lst.st_dev, lst.st_ino) != expected_inode
            or lst.st_nlink != 1
        ):
            raise error_cls(
                "workspace.revision_conflict",
                f"Staged destination '{leaf}' identity diverged after replacement.",
                category="concurrency",
            )

    o_tmpfile = getattr(os, "O_TMPFILE", 0)
    if o_tmpfile:
        tfd = -1
        try:
            tfd = os.open(".", o_tmpfile | os.O_WRONLY, 0o600, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno not in _TMPFILE_UNSUPPORTED_ERRNOS:
                raise
            tfd = -1
        if tfd >= 0:
            linked = False
            tmp_inode: tuple[int, int] | None = None
            try:
                _populate(tfd)
                tmp_inode = _seal_and_check_staging_fd(
                    tfd,
                    mode=mode,
                    expect_nlink=0,
                    src_ino=src_ino,
                    leaf=leaf,
                    error_cls=error_cls,
                )
                _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
                try:
                    os.link(
                        f"/proc/self/fd/{tfd}",
                        tmp_name,
                        dst_dir_fd=parent_fd,
                        follow_symlinks=True,
                    )
                    linked = True
                except OSError as exc:
                    if exc.errno not in _TMPFILE_UNSUPPORTED_ERRNOS:
                        raise
                    if src_fd is not None:
                        os.lseek(src_fd, 0, os.SEEK_SET)
            finally:
                os.close(tfd)
            if linked and tmp_inode is not None:
                os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                _verify_published_leaf(tmp_inode)
                os.fsync(parent_fd)
                return

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    wfd = os.open(tmp_name, flags, 0o600, dir_fd=parent_fd)
    try:
        _populate(wfd)
        tmp_inode = _seal_and_check_staging_fd(
            wfd,
            mode=mode,
            expect_nlink=1,
            src_ino=src_ino,
            leaf=leaf,
            error_cls=error_cls,
        )
    finally:
        os.close(wfd)
    _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
    os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    _verify_published_leaf(tmp_inode)
    os.fsync(parent_fd)


def write_staged_bytes_nofollow(
    staging_dir: Path,
    relative_parts: Sequence[str],
    raw_bytes: bytes,
    *,
    mode: int | None = None,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    """Write *raw_bytes* into *staging_dir* using ``dir_fd`` + ``O_NOFOLLOW`` + ``O_TMPFILE``."""
    target_mode = default_file_mode() if mode is None else mode
    if not relative_parts:
        raise error_cls(
            "artifact.path_traversal",
            "Staged target relative path must not be empty.",
            category="contract",
        )
    leaf = validate_single_component(
        relative_parts[-1],
        label="staged filename",
        max_length=255,
        max_bytes=255,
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
    try:
        _stage_to_parent_fd(
            parent_fd,
            leaf,
            raw_bytes=raw_bytes,
            mode=target_mode,
            error_cls=error_cls,
        )
    finally:
        os.close(parent_fd)


def copy_file_to_staging_nofollow(
    staging_dir: Path,
    relative_parts: Sequence[str],
    src_file: Path,
    *,
    mode: int | None = None,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    """Copy *src_file* into *staging_dir* with strict parent/leaf ``O_NOFOLLOW`` isolation."""
    target_mode = default_file_mode() if mode is None else mode
    if not relative_parts:
        raise error_cls(
            "artifact.path_traversal",
            "Staged target relative path must not be empty.",
            category="contract",
        )
    leaf = validate_single_component(
        relative_parts[-1],
        label="staged filename",
        max_length=255,
        max_bytes=255,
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
    try:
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
            _stage_to_parent_fd(
                parent_fd,
                leaf,
                src_fd=rfd,
                src_ino=src_st.st_ino,
                mode=target_mode,
                error_cls=error_cls,
            )
        finally:
            os.close(rfd)
    finally:
        os.close(parent_fd)


def _write_all_fchmod_fsync(fd: int, raw: bytes, mode: int) -> tuple[int, int]:
    _write_all_bytes(fd, raw, "json in dir_fd")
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
    mode: int | None = None,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> tuple[int, int]:
    """Atomically write a JSON file directly inside an already-locked ``dir_fd`` (R11-02/R18-02).

    Prefers anonymous Linux ``O_TMPFILE`` so ``fsync`` and ``pre_replace_check`` complete with zero
    directory entries and zero error-path ``os.unlink`` calls. Fallback uses exclusive ``O_CREAT |
    O_EXCL | O_NOFOLLOW`` with zero error-path ``os.unlink``. Returns the persisted ``(dev, ino)``.
    """
    target_mode = default_file_mode() if mode is None else mode
    safe_name = validate_single_component(
        filename,
        label="json filename",
        max_length=255,
        max_bytes=255,
        error_cls=error_cls,
        category="contract",
    )
    raw = serialize_canonical_json(payload)
    tmp_prefix = ".head.json.tmp." if safe_name == "head.json" else ".ecc.tmp."
    tmp_name = f"{tmp_prefix}{os.getpid()}.{uuid.uuid4().hex[:12]}"

    o_tmpfile = getattr(os, "O_TMPFILE", 0)
    if o_tmpfile:
        tfd = -1
        try:
            tfd = os.open(".", o_tmpfile | os.O_WRONLY, target_mode, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno not in _TMPFILE_UNSUPPORTED_ERRNOS:
                raise
            tfd = -1
        if tfd >= 0:
            linked = False
            try:
                tmp_inode = _write_all_fchmod_fsync(tfd, raw, target_mode)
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
    wfd = os.open(tmp_name, flags, target_mode, dir_fd=dir_fd)
    try:
        tmp_inode = _write_all_fchmod_fsync(wfd, raw, target_mode)
    finally:
        os.close(wfd)
    if expected_dir_path is not None:
        verify_dir_fd_identity(dir_fd, expected_dir_path, error_cls=error_cls)
    if pre_replace_check is not None:
        pre_replace_check()
    os.replace(tmp_name, safe_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    os.fsync(dir_fd)
    return tmp_inode
