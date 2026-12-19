"""Ownership-bound assembly cleanup, staging snapshot scan, and no-overwrite dir rename.

Enforces R16-02, R17-03, R18-01, and R18-03:
- ZERO ``os.unlink`` calls anywhere in assembly cleanup (eliminating abort-path foreign-file
  deletion races). Only kernel-atomic non-recursive ``os.rmdir`` is ever invoked on positively
  verified empty assembly wrappers.
- Descriptor-bound ``scan_verified_staging_tree`` captures every staging directory/file inode plus
  regular-file size, timestamps, and Pass-1 SHA-256 directly from ``staging_attempt_fd``.
- ``rename_dir_noreplace`` uses Linux ``renameat2(..., RENAME_NOREPLACE)`` on native ``os.rename``
  so even an empty pre-existing destination directory cannot be silently overwritten.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import stat
from contextlib import suppress
from typing import TYPE_CHECKING

from chipcompiler.data.step.generation_lock import _raise_dir_open_error
from chipcompiler.data.step.generation_verify import MANIFEST_NAME
from chipcompiler.engine.storage.nfs_probe import GenerationCommitError

if TYPE_CHECKING:
    from chipcompiler.engine.storage.seal import SealedAssembly

_NATIVE_OS_RENAME = os.rename
_RENAME_NOREPLACE = 1

# (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns, sha256_hex)
StagingFileSnapshot = tuple[int, int, int, int, int, str]


def _get_libc_renameat2():
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, "renameat2", None)
        if fn is None:
            return None
        fn.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        fn.restype = ctypes.c_int
        return fn
    except OSError:
        return None


_LIBC_RENAMEAT2 = _get_libc_renameat2()


def rename_dir_noreplace(
    src_name: str,
    dst_name: str,
    *,
    src_dir_fd: int,
    dst_dir_fd: int,
    attempt_id: str,
) -> None:
    """Atomically publish *src_name* into *dst_dir_fd* without overwriting existing entries."""
    if os.rename is _NATIVE_OS_RENAME and _LIBC_RENAMEAT2 is not None:
        ctypes.set_errno(0)
        rc = _LIBC_RENAMEAT2(
            src_dir_fd,
            os.fsencode(src_name),
            dst_dir_fd,
            os.fsencode(dst_name),
            _RENAME_NOREPLACE,
        )
        if rc == 0:
            return
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise GenerationCommitError(
                "artifact.generation_exists",
                f"Generation '{attempt_id}' already exists; generations are immutable.",
                category="concurrency",
            )
        fallback_errnos = {errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL}
        if err == errno.ENOTDIR:
            with suppress(OSError):
                if stat.S_ISDIR(os.fstat(dst_dir_fd).st_mode):
                    fallback_errnos.add(errno.ENOTDIR)
        if err not in fallback_errnos:
            raise OSError(err, os.strerror(err), dst_name)

    try:
        os.stat(dst_name, dir_fd=dst_dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise GenerationCommitError(
            "artifact.generation_exists",
            f"Generation '{attempt_id}' already exists; generations are immutable.",
            category="concurrency",
        )
    os.rename(src_name, dst_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)


def scan_verified_staging_tree(
    staging_attempt_fd: int,
) -> tuple[
    dict[tuple[str, ...], tuple[int, int]],
    dict[tuple[str, ...], StagingFileSnapshot],
    list[str],
]:
    """Walk, validate, and hash the entire staging attempt strictly via ``staging_attempt_fd``."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    root_st = os.fstat(staging_attempt_fd)
    subtree_ids: dict[tuple[str, ...], tuple[int, int]] = {(): (root_st.st_dev, root_st.st_ino)}
    file_snapshots: dict[tuple[str, ...], StagingFileSnapshot] = {}
    validated_rels: list[str] = []

    def _walk(cur_fd: int, prefix: tuple[str, ...]) -> None:
        for name in sorted(os.listdir(cur_fd)):
            rel_tuple = (*prefix, name)
            rel_str = "/".join(rel_tuple)
            try:
                lst = os.lstat(name, dir_fd=cur_fd)
            except OSError as exc:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Staged entry '{rel_str}' vanished during validation: {exc}",
                    category="concurrency",
                ) from exc
            if stat.S_ISLNK(lst.st_mode):
                raise GenerationCommitError(
                    "artifact.symlink_forbidden",
                    f"Symlink forbidden inside immutable generation: {rel_str}",
                    category="contract",
                )
            if stat.S_ISDIR(lst.st_mode):
                try:
                    child_fd = os.open(name, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    _raise_dir_open_error(
                        exc,
                        rel_str,
                        path_for_lstat=name,
                        dir_fd=cur_fd,
                        error_cls=GenerationCommitError,
                        category="contract",
                    )
                try:
                    cst = os.fstat(child_fd)
                    if (cst.st_dev, cst.st_ino) != (lst.st_dev, lst.st_ino):
                        raise GenerationCommitError(
                            "workspace.revision_conflict",
                            f"Staged directory '{rel_str}' identity changed during validation.",
                            category="concurrency",
                        )
                    subtree_ids[rel_tuple] = (cst.st_dev, cst.st_ino)
                    _walk(child_fd, rel_tuple)
                finally:
                    os.close(child_fd)
                continue
            if not stat.S_ISREG(lst.st_mode):
                raise GenerationCommitError(
                    "artifact.unsupported_file_type",
                    f"Non-regular file forbidden inside immutable generation: {rel_str}",
                    category="contract",
                )
            if lst.st_nlink > 1:
                raise GenerationCommitError(
                    "artifact.shared_inode_forbidden",
                    f"Staged artifact shares a mutable hardlink (nlink={lst.st_nlink}): {rel_str}",
                    category="contract",
                )
            try:
                rfd = os.open(name, file_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Staged file '{rel_str}' unavailable during validation: {exc}",
                    category="concurrency",
                ) from exc
            try:
                pre_st = os.fstat(rfd)
                if (
                    not stat.S_ISREG(pre_st.st_mode)
                    or (pre_st.st_dev, pre_st.st_ino) != (lst.st_dev, lst.st_ino)
                    or pre_st.st_nlink > 1
                ):
                    raise GenerationCommitError(
                        "workspace.revision_conflict",
                        f"Staged artifact '{rel_str}' identity changed during validation.",
                        category="concurrency",
                    )
                hasher = hashlib.sha256()
                total = 0
                while chunk := os.read(rfd, 1024 * 1024):
                    hasher.update(chunk)
                    total += len(chunk)
                post_st = os.fstat(rfd)
                if (
                    total != pre_st.st_size
                    or post_st.st_size != pre_st.st_size
                    or post_st.st_mtime_ns != pre_st.st_mtime_ns
                    or post_st.st_ctime_ns != pre_st.st_ctime_ns
                    or post_st.st_nlink != 1
                ):
                    raise GenerationCommitError(
                        "workspace.revision_conflict",
                        f"Staged artifact '{rel_str}' mutated concurrently during validation.",
                        category="concurrency",
                    )
                subtree_ids[rel_tuple] = (pre_st.st_dev, pre_st.st_ino)
                file_snapshots[rel_tuple] = (
                    pre_st.st_dev,
                    pre_st.st_ino,
                    pre_st.st_size,
                    pre_st.st_mtime_ns,
                    pre_st.st_ctime_ns,
                    hasher.hexdigest(),
                )
            finally:
                os.close(rfd)
            if rel_tuple == (MANIFEST_NAME,):
                continue
            validated_rels.append(rel_str)

    _walk(staging_attempt_fd, ())
    return subtree_ids, file_snapshots, validated_rels


def verify_src_fd_unchanged(
    src_fd: int,
    expected_snapshot: StagingFileSnapshot,
    *,
    observed_digest: str,
    observed_size: int,
    label: str,
) -> None:
    """Confirm *src_fd* was never mutated mid-copy (size, timestamps, inode, & re-hash)."""
    exp_dev, exp_ino, exp_size, exp_mtime_ns, exp_ctime_ns, exp_sha = expected_snapshot
    if observed_size != exp_size or observed_digest != exp_sha:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Staged artifact '{label}' mutated concurrently during seal copy.",
            category="concurrency",
        )
    post_st = os.fstat(src_fd)
    if (
        not stat.S_ISREG(post_st.st_mode)
        or (post_st.st_dev, post_st.st_ino) != (exp_dev, exp_ino)
        or post_st.st_size != exp_size
        or post_st.st_mtime_ns != exp_mtime_ns
        or post_st.st_ctime_ns != exp_ctime_ns
        or post_st.st_nlink != 1
    ):
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Staged artifact '{label}' metadata changed concurrently during seal copy.",
            category="concurrency",
        )
    os.lseek(src_fd, 0, os.SEEK_SET)
    verify_hasher = hashlib.sha256()
    verify_size = 0
    while chunk := os.read(src_fd, 1024 * 1024):
        verify_hasher.update(chunk)
        verify_size += len(chunk)
    final_st = os.fstat(src_fd)
    if (
        verify_size != exp_size
        or verify_hasher.hexdigest() != exp_sha
        or (final_st.st_dev, final_st.st_ino) != (exp_dev, exp_ino)
        or final_st.st_size != exp_size
        or final_st.st_mtime_ns != exp_mtime_ns
        or final_st.st_ctime_ns != exp_ctime_ns
        or final_st.st_nlink != 1
    ):
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Staged artifact '{label}' failed post-copy integrity re-verification.",
            category="concurrency",
        )


def cleanup_empty_assembly_wrapper(
    gen_fd: int,
    parent_name: str,
    parent_inode: tuple[int, int],
    attempt_id: str,
    attempt_inode: tuple[int, int] | None,
) -> None:
    """Best-effort non-recursive ``os.rmdir`` on empty aborted wrapper (ZERO ``os.unlink``)."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if attempt_inode is not None:
        with suppress(OSError):
            pfd = os.open(parent_name, dir_flags, dir_fd=gen_fd)
            try:
                pst = os.fstat(pfd)
                if (pst.st_dev, pst.st_ino) == parent_inode:
                    ast = os.lstat(attempt_id, dir_fd=pfd)
                    if not stat.S_ISLNK(ast.st_mode) and (ast.st_dev, ast.st_ino) == attempt_inode:
                        os.rmdir(attempt_id, dir_fd=pfd)
            finally:
                os.close(pfd)
    with suppress(OSError):
        pst_now = os.lstat(parent_name, dir_fd=gen_fd)
        if not stat.S_ISLNK(pst_now.st_mode) and (pst_now.st_dev, pst_now.st_ino) == parent_inode:
            os.rmdir(parent_name, dir_fd=gen_fd)


def cleanup_sealed_assembly(
    gen_fd: int,
    assembly: SealedAssembly,
    *,
    published: bool,
) -> bool:
    """Clean up owned assembly wrapper safely with ZERO ``os.unlink`` calls (R16-02/R17-03/R18-01).

    When *published* is True, fails closed (returns False) if wrapper identity changed,
    ``os.listdir`` fails or sees foreign entries, or non-recursive ``os.rmdir`` fails.
    When *published* is False (abort), never unlinks files inside ``.seal.<uuid>`` — only closes
    descriptors and removes empty wrapper directories via kernel-atomic ``os.rmdir``.
    """
    clean = True
    if published:
        try:
            pst = os.fstat(assembly.parent_fd)
            if (pst.st_dev, pst.st_ino) != assembly.parent_inode or os.listdir(assembly.parent_fd):
                clean = False
        except OSError:
            clean = False
    with suppress(OSError):
        os.close(assembly.attempt_fd)
    with suppress(OSError):
        os.close(assembly.parent_fd)
    if published:
        if not clean:
            return False
        try:
            pst_now = os.lstat(assembly.parent_name, dir_fd=gen_fd)
            if (
                stat.S_ISLNK(pst_now.st_mode)
                or (pst_now.st_dev, pst_now.st_ino) != assembly.parent_inode
            ):
                return False
            os.rmdir(assembly.parent_name, dir_fd=gen_fd)
        except OSError:
            return False
        return True
    cleanup_empty_assembly_wrapper(
        gen_fd,
        assembly.parent_name,
        assembly.parent_inode,
        assembly.attempt_id,
        assembly.attempt_id_inode,
    )
    return True
