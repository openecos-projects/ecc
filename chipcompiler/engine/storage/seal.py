"""Writer-isolated private copy-on-seal & owned assembly builder (R14-F02/R16-02/R18-01/R18-03).

Extracted from ``chipcompiler.engine.storage.commit`` to keep storage modules cohesive and < 700 L.
Every published artifact and manifest inode is constructed anonymously via Linux ``O_TMPFILE``
(mode ``0o000``, zero directory entries until ``fchmod(0o444)`` + ``fsync`` completes, linked
exclusively with zero overwrite) or directly at its destination name inside the private ``0o700``
assembly directory with ``O_CREAT | O_EXCL | O_NOFOLLOW`` mode ``0o000`` (zero ``os.replace``,
zero sibling temp unlink, zero pathname-based ``os.chmod``). Source reads stay bound to the
already-opened ``staging_attempt_fd`` and verified ``staging_subtree_ids`` throughout sealing.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.step.generation_lock import verify_dir_fd_identity
from chipcompiler.data.step.generation_staging import serialize_canonical_json
from chipcompiler.data.step.generation_verify import (
    MANIFEST_NAME,
    ArtifactEntry,
    ArtifactManifest,
)
from chipcompiler.engine.storage.nfs_probe import GenerationCommitError
from chipcompiler.engine.storage.seal_cleanup import (
    StagingDirSnapshot,
    StagingFileSnapshot,
    cleanup_sealed_assembly,
    verify_src_fd_unchanged,
    verify_staging_tree_consistent,
)

__all__ = [
    "SealedAssembly",
    "build_sealed_assembly",
    "cleanup_sealed_assembly",
]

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


@dataclass(frozen=True)
class SealedAssembly:
    """Writer-isolated assembly directory ready for atomic publish rename into ``gen_fd``."""

    parent_name: str
    parent_fd: int
    parent_inode: tuple[int, int]
    attempt_id: str
    attempt_fd: int
    attempt_id_inode: tuple[int, int]
    manifest: ArtifactManifest
    manifest_sha256: str
    manifest_inode: tuple[int, int]
    sealed_ctimes: dict[str, int]
    created_dirs: tuple[tuple[tuple[str, ...], tuple[int, int]], ...]


def _stream_and_seal_fd(
    dst_fd: int,
    *,
    src_fd: int | None,
    raw_bytes: bytes | None,
    expected_src_snapshot: StagingFileSnapshot | None,
    label: str,
    expect_nlink: int,
) -> tuple[str, int, os.stat_result]:
    """Write payload, verify birth & source isolation, apply ``fchmod(0o444)`` BEFORE ``fsync``."""
    try:
        birth_st = os.fstat(dst_fd)
        if (
            not stat.S_ISREG(birth_st.st_mode)
            or birth_st.st_nlink != expect_nlink
            or (birth_st.st_mode & 0o222) != 0
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Sealed inode birth isolation check failed for '{label}'.",
                category="concurrency",
            )
        hasher = hashlib.sha256()
        size_bytes = 0
        if src_fd is not None:
            while chunk := os.read(src_fd, 1024 * 1024):
                view = memoryview(chunk)
                while view:
                    written = os.write(dst_fd, view)
                    view = view[written:]
                hasher.update(chunk)
                size_bytes += len(chunk)
            digest = hasher.hexdigest()
            if expected_src_snapshot is not None:
                verify_src_fd_unchanged(
                    src_fd,
                    expected_src_snapshot,
                    observed_digest=digest,
                    observed_size=size_bytes,
                    label=label,
                )
        else:
            payload = raw_bytes or b""
            view = memoryview(payload)
            while view:
                written = os.write(dst_fd, view)
                view = view[written:]
            hasher.update(payload)
            size_bytes = len(payload)
            digest = hasher.hexdigest()

        # R15-02: Apply read-only 0o444 mode BEFORE the final file durability fsync barrier.
        os.fchmod(dst_fd, 0o444)
        os.fsync(dst_fd)
        post_st = os.fstat(dst_fd)
        if (
            post_st.st_nlink != expect_nlink
            or (post_st.st_mode & 0o222) != 0
            or (post_st.st_mode & 0o444) != 0o444
            or post_st.st_size != size_bytes
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Sealed file '{label}' failed post-fsync immutability verification.",
                category="concurrency",
            )
        return digest, size_bytes, post_st
    except GenerationCommitError:
        raise
    except OSError as exc:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Failed to seal '{label}' read-only (0o444): {exc}",
            category="concurrency",
        ) from exc


def _finalize_sealed_leaf(
    *,
    dst_parent_fd: int,
    leaf: str,
    expected_inode: tuple[int, int],
    digest: str,
    size_bytes: int,
    label: str,
) -> tuple[str, int, tuple[int, int], int]:
    """Verify sealed destination inode/mode/link count and fsync parent directory."""
    try:
        final_st = os.lstat(leaf, dir_fd=dst_parent_fd)
        if (
            stat.S_ISLNK(final_st.st_mode)
            or not stat.S_ISREG(final_st.st_mode)
            or (final_st.st_dev, final_st.st_ino) != expected_inode
            or final_st.st_nlink != 1
            or (final_st.st_mode & 0o222) != 0
            or (final_st.st_mode & 0o444) != 0o444
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Sealed file '{label}' inode/mode diverged after seal.",
                category="concurrency",
            )
        os.fsync(dst_parent_fd)
        return digest, size_bytes, expected_inode, final_st.st_ctime_ns
    except GenerationCommitError:
        raise
    except OSError as exc:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Failed to finalize sealed '{label}': {exc}",
            category="concurrency",
        ) from exc


def _try_seal_via_tmpfile(
    *,
    src_fd: int | None,
    raw_bytes: bytes | None,
    expected_src_snapshot: StagingFileSnapshot | None,
    dst_parent_fd: int,
    leaf: str,
    label: str,
) -> tuple[str, int, tuple[int, int], int] | None:
    """Seal into an anonymous Linux ``O_TMPFILE`` inode and link exclusively at *leaf* (R18-01).

    Falls back ONLY on unsupported-operation errnos (never on ``EEXIST``/``EIO``/``ENOSPC``).
    Performs zero pathname-based ``os.chmod`` and zero destructive error unlink of foreign entries.
    """
    o_tmpfile = getattr(os, "O_TMPFILE", 0)
    if not o_tmpfile:
        return None
    try:
        tfd = os.open(".", o_tmpfile | os.O_WRONLY, 0o000, dir_fd=dst_parent_fd)
    except OSError as exc:
        if exc.errno in _TMPFILE_UNSUPPORTED_ERRNOS:
            return None
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Failed to allocate anonymous temp inode for '{label}': {exc}",
            category="concurrency",
        ) from exc
    try:
        digest, size_bytes, post_st = _stream_and_seal_fd(
            tfd,
            src_fd=src_fd,
            raw_bytes=raw_bytes,
            expected_src_snapshot=expected_src_snapshot,
            label=label,
            expect_nlink=0,
        )
        expected_inode = (post_st.st_dev, post_st.st_ino)
        try:
            os.link(
                f"/proc/self/fd/{tfd}",
                leaf,
                dst_dir_fd=dst_parent_fd,
                follow_symlinks=True,
            )
        except OSError as exc:
            if exc.errno in _TMPFILE_UNSUPPORTED_ERRNOS:
                if src_fd is not None:
                    os.lseek(src_fd, 0, os.SEEK_SET)
                return None
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Exclusive destination link failed for '{label}': {exc}",
                category="concurrency",
            ) from exc
    finally:
        os.close(tfd)

    return _finalize_sealed_leaf(
        dst_parent_fd=dst_parent_fd,
        leaf=leaf,
        expected_inode=expected_inode,
        digest=digest,
        size_bytes=size_bytes,
        label=label,
    )


def _seal_stream_to_private_inode(
    *,
    src_fd: int | None,
    raw_bytes: bytes | None,
    expected_src_snapshot: StagingFileSnapshot | None,
    dst_parent_fd: int,
    leaf: str,
    label: str,
) -> tuple[str, int, tuple[int, int], int]:
    """Seal bytes atomically with zero overwrite, pathname chmod, or temp unlink (R18-01).

    Primary path uses anonymous ``O_TMPFILE`` + exclusive ``linkat``. Fallback creates *leaf*
    directly inside the private ``0o700`` assembly dir with ``O_WRONLY | O_CREAT | O_EXCL |
    O_NOFOLLOW`` mode ``0o000`` (kernel-atomic no-overwrite, never ``os.replace``, never sibling
    temp unlink) and seals via descriptor-only ``os.fchmod(dst_fd, 0o444)`` + ``os.fsync(dst_fd)``.
    """
    tmpfile_res = _try_seal_via_tmpfile(
        src_fd=src_fd,
        raw_bytes=raw_bytes,
        expected_src_snapshot=expected_src_snapshot,
        dst_parent_fd=dst_parent_fd,
        leaf=leaf,
        label=label,
    )
    if tmpfile_res is not None:
        return tmpfile_res

    dst_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        dst_fd = os.open(leaf, dst_flags, 0o000, dir_fd=dst_parent_fd)
    except OSError as exc:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Exclusive creation of sealed '{label}' failed: {exc}",
            category="concurrency",
        ) from exc
    try:
        digest, size_bytes, post_st = _stream_and_seal_fd(
            dst_fd,
            src_fd=src_fd,
            raw_bytes=raw_bytes,
            expected_src_snapshot=expected_src_snapshot,
            label=label,
            expect_nlink=1,
        )
        expected_inode = (post_st.st_dev, post_st.st_ino)
    finally:
        os.close(dst_fd)

    return _finalize_sealed_leaf(
        dst_parent_fd=dst_parent_fd,
        leaf=leaf,
        expected_inode=expected_inode,
        digest=digest,
        size_bytes=size_bytes,
        label=label,
    )


def _open_verified_staging_parent_fd(
    staging_attempt_fd: int,
    dir_parts: Sequence[str],
    staging_subtree_ids: Mapping[tuple[str, ...], tuple[int, int]],
) -> int:
    """Traverse *dir_parts* strictly from already-open ``staging_attempt_fd`` and verify every
    directory inode against the captured ``staging_subtree_ids`` snapshot (R18-03).
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.dup(staging_attempt_fd)
    prefix: tuple[str, ...] = ()
    try:
        root_expected = staging_subtree_ids.get(())
        rst = os.fstat(cur_fd)
        if root_expected is not None and (rst.st_dev, rst.st_ino) != root_expected:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                "Staging root inode diverged during sealed copy.",
                category="concurrency",
            )
        for part in dir_parts:
            prefix = (*prefix, part)
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Staging subdirectory '{'/'.join(prefix)}' unavailable during seal: {exc}",
                    category="concurrency",
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
            nst = os.fstat(cur_fd)
            if staging_subtree_ids.get(prefix) != (nst.st_dev, nst.st_ino):
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Staging subdirectory '{'/'.join(prefix)}' identity changed during seal.",
                    category="concurrency",
                )
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _mkdir_and_open_empty_dir(
    parent_fd: int,
    name: str,
    mode: int,
    *,
    label: str,
) -> tuple[int, tuple[int, int]]:
    """Create *name* exclusively, open via ``O_DIRECTORY | O_NOFOLLOW``, and verify empty."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    os.mkdir(name, mode, dir_fd=parent_fd)
    fd = os.open(name, dir_flags, dir_fd=parent_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or os.listdir(fd):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Newly created assembly directory '{label}' failed ownership/emptiness check.",
                category="concurrency",
            )
        return fd, (st.st_dev, st.st_ino)
    except BaseException:
        os.close(fd)
        raise


def _ensure_assembly_subdir(
    attempt_fd: int,
    parts: Sequence[str],
    created_dirs: list[tuple[tuple[str, ...], tuple[int, int]]],
    seen_dirs: dict[tuple[str, ...], tuple[int, int]],
) -> int:
    """Create-or-verify owned subdirectories inside ``attempt_fd`` (never adopts foreign dirs)."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.dup(attempt_fd)
    prefix: tuple[str, ...] = ()
    try:
        for part in parts:
            prefix = (*prefix, part)
            expected_inode = seen_dirs.get(prefix)
            if expected_inode is None:
                try:
                    next_fd, inode = _mkdir_and_open_empty_dir(
                        cur_fd, part, 0o755, label="/".join(prefix)
                    )
                except OSError as exc:
                    raise GenerationCommitError(
                        "workspace.revision_conflict",
                        f"Exclusive assembly subdirectory creation failed for "
                        f"'{'/'.join(prefix)}': {exc}",
                        category="concurrency",
                    ) from exc
                seen_dirs[prefix] = inode
                created_dirs.append((prefix, inode))
            else:
                try:
                    next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    raise GenerationCommitError(
                        "workspace.revision_conflict",
                        f"Assembly subdirectory '{'/'.join(prefix)}' unavailable: {exc}",
                        category="concurrency",
                    ) from exc
                st = os.fstat(next_fd)
                if (st.st_dev, st.st_ino) != expected_inode:
                    os.close(next_fd)
                    raise GenerationCommitError(
                        "workspace.revision_conflict",
                        f"Assembly subdirectory '{'/'.join(prefix)}' identity changed during seal.",
                        category="concurrency",
                    )
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _open_verified_assembly_subdir(
    attempt_fd: int,
    parts: Sequence[str],
    seen_dirs: Mapping[tuple[str, ...], tuple[int, int]],
) -> int:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.dup(attempt_fd)
    prefix: tuple[str, ...] = ()
    try:
        for part in parts:
            prefix = (*prefix, part)
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Sealed assembly subdirectory vanished: {'/'.join(prefix)}",
                    category="concurrency",
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
            st = os.fstat(cur_fd)
            if seen_dirs.get(prefix) != (st.st_dev, st.st_ino):
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Sealed assembly subdirectory inode changed: {'/'.join(prefix)}",
                    category="concurrency",
                )
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def build_sealed_assembly(
    *,
    gen_fd: int,
    generations_root: Path,
    staging_dir: Path,
    staging_attempt_fd: int,
    expected_staging_attempt_id: tuple[int, int],
    staging_subtree_ids: Mapping[tuple[str, ...], tuple[int, int]],
    staging_dir_snapshots: Mapping[tuple[str, ...], StagingDirSnapshot],
    staging_file_snapshots: Mapping[tuple[str, ...], StagingFileSnapshot],
    step_id: str,
    attempt_id: str,
    writer_generation: int,
    upstream_generation_ids: dict[str, str],
    validated_rels: Sequence[str],
) -> SealedAssembly:
    """Seal all validated artifacts and manifest inside an exclusive ``0o700`` private directory
    under locked ``gen_fd``, reading exclusively from verified ``staging_attempt_fd`` (R18-01/03).
    """
    src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    parent_name = f".seal.{uuid.uuid4().hex[:16]}"
    parent_fd = -1
    parent_inode: tuple[int, int] | None = None
    attempt_fd = -1
    attempt_inode: tuple[int, int] | None = None
    created_dirs: list[tuple[tuple[str, ...], tuple[int, int]]] = []
    seen_dirs: dict[tuple[str, ...], tuple[int, int]] = {}
    sealed_ctimes: dict[str, int] = {}

    try:
        verify_dir_fd_identity(gen_fd, generations_root, error_cls=GenerationCommitError)
        verify_dir_fd_identity(staging_attempt_fd, staging_dir, error_cls=GenerationCommitError)
        sa_st = os.fstat(staging_attempt_fd)
        if (sa_st.st_dev, sa_st.st_ino) != expected_staging_attempt_id:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Staging descriptor identity changed before seal for '{attempt_id}'.",
                category="concurrency",
            )

        parent_fd, parent_inode = _mkdir_and_open_empty_dir(
            gen_fd, parent_name, 0o700, label=parent_name
        )
        os.fchmod(parent_fd, 0o700)

        attempt_fd, attempt_inode = _mkdir_and_open_empty_dir(
            parent_fd, attempt_id, 0o755, label=attempt_id
        )

        entries: list[ArtifactEntry] = []
        for rel in validated_rels:
            parts = tuple(rel.split("/"))
            verify_dir_fd_identity(staging_attempt_fd, staging_dir, error_cls=GenerationCommitError)
            src_parent_fd = _open_verified_staging_parent_fd(
                staging_attempt_fd, parts[:-1], staging_subtree_ids
            )
            dst_parent_fd = -1
            try:
                dst_parent_fd = _ensure_assembly_subdir(
                    attempt_fd, parts[:-1], created_dirs, seen_dirs
                )
                leaf = parts[-1]
                try:
                    src_fd = os.open(leaf, src_flags, dir_fd=src_parent_fd)
                except OSError as exc:
                    raise GenerationCommitError(
                        "workspace.revision_conflict",
                        f"Staged artifact '{rel}' unavailable during seal: {exc}",
                        category="concurrency",
                    ) from exc
                try:
                    src_st = os.fstat(src_fd)
                    if not stat.S_ISREG(src_st.st_mode):
                        raise GenerationCommitError(
                            "artifact.unsupported_file_type",
                            f"Non-regular file forbidden inside immutable generation: {rel}",
                            category="contract",
                        )
                    if src_st.st_nlink > 1:
                        raise GenerationCommitError(
                            "artifact.shared_inode_forbidden",
                            f"Staged artifact shares a mutable hardlink "
                            f"(nlink={src_st.st_nlink}): {rel}",
                            category="contract",
                        )
                    src_snap = staging_file_snapshots.get(parts)
                    if (
                        src_snap is None
                        or (src_st.st_dev, src_st.st_ino) != (src_snap[0], src_snap[1])
                        or src_st.st_size != src_snap[2]
                        or src_st.st_mtime_ns != src_snap[3]
                        or src_st.st_ctime_ns != src_snap[4]
                    ):
                        raise GenerationCommitError(
                            "workspace.revision_conflict",
                            f"Staged artifact '{rel}' inode/metadata changed before seal copy.",
                            category="concurrency",
                        )
                    digest, size_bytes, finode, ctime_ns = _seal_stream_to_private_inode(
                        src_fd=src_fd,
                        raw_bytes=None,
                        expected_src_snapshot=src_snap,
                        dst_parent_fd=dst_parent_fd,
                        leaf=leaf,
                        label=rel,
                    )
                finally:
                    os.close(src_fd)
            finally:
                if dst_parent_fd >= 0:
                    os.close(dst_parent_fd)
                os.close(src_parent_fd)
            sealed_ctimes[rel] = ctime_ns
            entries.append(
                ArtifactEntry(
                    relative_path=rel,
                    sha256=digest,
                    size_bytes=size_bytes,
                    dev=finode[0],
                    ino=finode[1],
                )
            )

        verify_dir_fd_identity(staging_attempt_fd, staging_dir, error_cls=GenerationCommitError)
        # R20-06/R21-04: Verify staging membership, dir timestamps, & file snapshots stay invariant.
        verify_staging_tree_consistent(
            staging_attempt_fd,
            staging_subtree_ids,
            staging_dir_snapshots,
            staging_file_snapshots,
        )

        manifest = ArtifactManifest(
            schema_version=1,
            step_id=step_id,
            attempt_id=attempt_id,
            writer_generation=writer_generation,
            upstream_generation_ids=upstream_generation_ids,
            files=tuple(entries),
        )
        manifest_bytes = serialize_canonical_json(manifest.to_dict())
        manifest_sha, _msize, manifest_inode, m_ctime_ns = _seal_stream_to_private_inode(
            src_fd=None,
            raw_bytes=manifest_bytes,
            expected_src_snapshot=None,
            dst_parent_fd=attempt_fd,
            leaf=MANIFEST_NAME,
            label=f"{attempt_id}/{MANIFEST_NAME}",
        )
        sealed_ctimes[MANIFEST_NAME] = m_ctime_ns

        # R16-01/02: Seal all internal subdirectories 0o555 bottom-up + fsync before publish.
        for d_parts, _d_inode in reversed(created_dirs):
            dfd = _open_verified_assembly_subdir(attempt_fd, d_parts, seen_dirs)
            try:
                os.fchmod(dfd, 0o555)
                os.fsync(dfd)
            finally:
                os.close(dfd)

        os.fsync(attempt_fd)
        os.fsync(parent_fd)
        return SealedAssembly(
            parent_name=parent_name,
            parent_fd=parent_fd,
            parent_inode=parent_inode,
            attempt_id=attempt_id,
            attempt_fd=attempt_fd,
            attempt_id_inode=attempt_inode,
            manifest=manifest,
            manifest_sha256=manifest_sha,
            manifest_inode=manifest_inode,
            sealed_ctimes=sealed_ctimes,
            created_dirs=tuple(created_dirs),
        )
    except BaseException:
        if attempt_fd >= 0:
            with suppress(OSError):
                os.close(attempt_fd)
        if parent_fd >= 0:
            with suppress(OSError):
                os.close(parent_fd)
        raise
