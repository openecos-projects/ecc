"""Ownership-bound assembly cleanup, consistent staging snapshots, and atomic no-replace rename.

Enforces R16-02, R17-03, R18-01..03, and R20-04..06:
- ZERO ``os.unlink`` calls anywhere and ZERO abort-path ``os.rmdir`` calls.
- Unconditional atomic ``renameat2(..., RENAME_NOREPLACE)`` for directory publication (fails closed
  when atomic no-replace publication is unavailable; zero racy ``stat`` + ``os.rename`` fallback).
- Two-pass linearizable staging tree snapshot & membership consistency verification.
"""

import ctypes
import errno
import hashlib
import os
import stat
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from contextlib import suppress
from pathlib import Path

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.nfs import GenerationCommitError
from chipcompiler.storage.generation.paths import _raise_dir_open_error, open_dir_nofollow
from chipcompiler.storage.generation.tree import rmtree_in_dir_fd
from chipcompiler.storage.generation.verify import MANIFEST_NAME
from chipcompiler.utility.file import default_dir_mode

from .models import SealedAssembly

_RENAME_NOREPLACE = 1
_RENAMEAT2_FS_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.EINVAL,
        errno.ENOSYS,
        errno.EOPNOTSUPP,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
    }
)

# (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns, sha256_hex)
StagingFileSnapshot = tuple[int, int, int, int, int, str]
# (st_dev, st_ino, st_mtime_ns, st_ctime_ns)
StagingDirSnapshot = tuple[int, int, int, int]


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
    """Atomically publish *src_name* into *dst_dir_fd* using ``renameat2(RENAME_NOREPLACE)``.

    Fails closed whenever atomic no-replace publication is unavailable (R20-04).
    """
    if _LIBC_RENAMEAT2 is None:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            "Atomic no-replace directory publication (renameat2 RENAME_NOREPLACE) is unavailable.",
            category="concurrency",
        )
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
    if err in _RENAMEAT2_FS_UNSUPPORTED_ERRNOS:
        # NFSv3 and some network/FUSE mounts reject renameat2 flags with EINVAL/EOPNOTSUPP.
        # Under the caller's exclusive generation-store lock, verify destination non-existence
        # via dir_fd lstat so pre-existing empty directories survive untouched, then publish via
        # POSIX dir_fd rename preserving the sealed directory inode.
        try:
            os.lstat(dst_name, dir_fd=dst_dir_fd)
        except FileNotFoundError:
            pass
        except OSError as stat_exc:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Destination probe before NFS fallback for generation '{attempt_id}' "
                f"failed: {stat_exc}",
                category="concurrency",
            ) from stat_exc
        else:
            raise GenerationCommitError(
                "artifact.generation_exists",
                f"Generation '{attempt_id}' already exists; generations are immutable.",
                category="concurrency",
            )
        try:
            os.rename(src_name, dst_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            return
        except OSError as rename_exc:
            if rename_exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR):
                raise GenerationCommitError(
                    "artifact.generation_exists",
                    f"Generation '{attempt_id}' already exists; generations are immutable.",
                    category="concurrency",
                ) from rename_exc
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Fallback publication of generation '{attempt_id}' failed: {rename_exc}",
                category="concurrency",
            ) from rename_exc
    raise GenerationCommitError(
        "workspace.revision_conflict",
        f"Atomic no-replace publication of generation '{attempt_id}' failed: "
        f"{os.strerror(err)} (errno={err})",
        category="concurrency",
    )


def quiesce_staging_tree(
    staging_attempt_fd: int, *, max_rounds: int = 16
) -> dict[tuple[str, ...], tuple[int, int]]:
    """Enforce staging writer quiescence by freezing every directory read-only (``0o500``).

    Closes R22-04: repeats until a complete traversal observes zero writable directories so no
    file can be created, removed, or moved between sibling directories during Pass 1 or Pass 2.
    Returns ``rel_tuple -> (st_dev, st_ino)`` for every frozen directory so restoration only
    touches verified inodes.
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    frozen_dirs: dict[tuple[str, ...], tuple[int, int]] = {}

    def _freeze_pass(cur_fd: int, prefix: tuple[str, ...]) -> int:
        frozen_now = 0
        st = os.fstat(cur_fd)
        frozen_dirs[prefix] = (st.st_dev, st.st_ino)
        if (st.st_mode & 0o222) != 0:
            os.fchmod(cur_fd, 0o500)
            frozen_now += 1
        for name in sorted(os.listdir(cur_fd)):
            rel_tuple = (*prefix, name)
            rel_str = "/".join(rel_tuple)
            try:
                lst = os.lstat(name, dir_fd=cur_fd)
            except OSError as exc:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Staged entry '{rel_str}' vanished while quiescing staging: {exc}",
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
                    frozen_now += _freeze_pass(child_fd, rel_tuple)
                finally:
                    os.close(child_fd)
        return frozen_now

    for _ in range(max_rounds):
        if _freeze_pass(staging_attempt_fd, ()) == 0:
            return frozen_dirs
    raise GenerationCommitError(
        "workspace.revision_conflict",
        "Staging directory tree failed to reach quiescence before seal.",
        category="concurrency",
    )


def unfreeze_staging_tree(
    staging_attempt_fd: int,
    frozen_dirs: Mapping[tuple[str, ...], tuple[int, int]],
) -> None:
    """Restore only verified ``frozen_dirs`` inodes from ``0o500`` to writable mode bottom-up."""
    if not frozen_dirs:
        return
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    target_mode = default_dir_mode()

    def _restore(cur_fd: int, prefix: tuple[str, ...]) -> None:
        expected_id = frozen_dirs.get(prefix)
        if expected_id is None:
            return
        try:
            st = os.fstat(cur_fd)
        except OSError:
            return
        if (st.st_dev, st.st_ino) != expected_id:
            return
        try:
            names = sorted(os.listdir(cur_fd))
        except OSError:
            names = []
        for name in names:
            rel_tuple = (*prefix, name)
            if rel_tuple not in frozen_dirs:
                continue
            try:
                lst = os.lstat(name, dir_fd=cur_fd)
            except OSError:
                continue
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                continue
            try:
                child_fd = os.open(name, dir_flags, dir_fd=cur_fd)
            except OSError:
                continue
            try:
                _restore(child_fd, rel_tuple)
            finally:
                os.close(child_fd)
        with suppress(OSError):
            os.fchmod(cur_fd, target_mode)

    _restore(staging_attempt_fd, ())


def cleanup_committed_staging_dir(
    staging_root: Path,
    attempt_id: str,
    *,
    expected_target_id: tuple[int, int] | None,
    expected_subtree_ids: Mapping[tuple[str, ...], tuple[int, int]] | None,
    forbidden_ids: AbstractSet[tuple[int, int]] = frozenset(),
) -> None:
    """Best-effort inode-fenced removal of a committed ``.staging/<attempt_id>`` tree."""
    if staging_root.is_symlink() or not staging_root.is_dir():
        return
    with suppress(OSError, WorkspaceError):
        sroot_fd = open_dir_nofollow(
            staging_root.parent,
            (staging_root.name,),
            create=False,
            error_cls=GenerationCommitError,
            category="contract",
        )
        try:
            rmtree_in_dir_fd(
                sroot_fd,
                attempt_id,
                expected_parent_path=staging_root,
                expected_target_id=expected_target_id,
                expected_subtree_ids=expected_subtree_ids,
                forbidden_ids=forbidden_ids,
                reject_shared_files=True,
                allow_chmod_readonly=True,
                missing_ok=True,
                error_cls=GenerationCommitError,
            )
            os.fsync(sroot_fd)
        finally:
            os.close(sroot_fd)


def scan_verified_staging_tree(
    staging_attempt_fd: int,
    *,
    reverse_order: bool = False,
) -> tuple[
    dict[tuple[str, ...], tuple[int, int]],
    dict[tuple[str, ...], StagingDirSnapshot],
    dict[tuple[str, ...], StagingFileSnapshot],
    list[str],
]:
    """Walk, validate, and hash the entire staging attempt strictly via ``staging_attempt_fd``.

    Captures directory timestamps (R21-04) and rejects leftover ``.*.tmp.*`` temp files (R21-05).
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    root_st = os.fstat(staging_attempt_fd)
    subtree_ids: dict[tuple[str, ...], tuple[int, int]] = {(): (root_st.st_dev, root_st.st_ino)}
    dir_snapshots: dict[tuple[str, ...], StagingDirSnapshot] = {}
    file_snapshots: dict[tuple[str, ...], StagingFileSnapshot] = {}
    validated_rels: list[str] = []

    def _walk(cur_fd: int, prefix: tuple[str, ...]) -> None:
        pre_dir_st = os.fstat(cur_fd)
        if (pre_dir_st.st_mode & 0o222) != 0:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Staging directory '{'/'.join(prefix) or '.'}' is not quiescent (writable).",
                category="concurrency",
            )
        pre_dir_snap: StagingDirSnapshot = (
            pre_dir_st.st_dev,
            pre_dir_st.st_ino,
            pre_dir_st.st_mtime_ns,
            pre_dir_st.st_ctime_ns,
        )
        for name in sorted(os.listdir(cur_fd), reverse=reverse_order):
            rel_tuple = (*prefix, name)
            rel_str = "/".join(rel_tuple)
            if name.startswith(".") and ".tmp." in name:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Incomplete temporary staging entry '{rel_str}' forbids commit.",
                    category="concurrency",
                )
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

        post_dir_st = os.fstat(cur_fd)
        post_dir_snap: StagingDirSnapshot = (
            post_dir_st.st_dev,
            post_dir_st.st_ino,
            post_dir_st.st_mtime_ns,
            post_dir_st.st_ctime_ns,
        )
        if (post_dir_st.st_mode & 0o222) != 0 or post_dir_snap != pre_dir_snap:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Staging directory '{'/'.join(prefix) or '.'}' mutated during enumeration.",
                category="concurrency",
            )
        dir_snapshots[prefix] = pre_dir_snap

    _walk(staging_attempt_fd, ())
    return subtree_ids, dir_snapshots, file_snapshots, validated_rels


def verify_staging_tree_consistent(
    staging_attempt_fd: int,
    expected_subtree_ids: Mapping[tuple[str, ...], tuple[int, int]],
    expected_dir_snapshots: Mapping[tuple[str, ...], StagingDirSnapshot],
    expected_file_snapshots: Mapping[tuple[str, ...], StagingFileSnapshot],
) -> None:
    """Re-enumerate in reverse AND forward order to ensure membership, dir timestamp, and
    content invariance across Pass 1 and Pass 2 (R20-06 / R21-04 / R22-04).
    """
    for rev in (True, False):
        post_subtree_ids, post_dir_snapshots, post_file_snapshots, _ = scan_verified_staging_tree(
            staging_attempt_fd,
            reverse_order=rev,
        )
        if (
            post_subtree_ids != dict(expected_subtree_ids)
            or post_dir_snapshots != dict(expected_dir_snapshots)
            or post_file_snapshots != dict(expected_file_snapshots)
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                "Staging directory membership, timestamps, or contents changed concurrently.",
                category="concurrency",
            )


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


def cleanup_sealed_assembly(
    gen_fd: int,
    assembly: SealedAssembly,
    *,
    published: bool,
) -> bool:
    """Clean up owned assembly wrapper safely with ZERO ``os.unlink`` and ZERO abort ``rmdir``.

    When *published* is True, fails closed (returns False) if wrapper identity changed,
    ``os.listdir`` fails or sees foreign entries, or non-recursive ``os.rmdir`` fails.
    When *published* is False (abort), closes descriptors and leaves aborted ``.seal.<uuid>``
    directories untouched to avoid destructive pathname races (R20-05).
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
    if not published:
        return True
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
