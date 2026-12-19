"""Writer-isolated private copy-on-seal and post-rename tree verification (R14-F02 / R15-02).

Extracted from ``chipcompiler.engine.storage.commit`` to keep storage modules cohesive and < 700 L.
Every published artifact and manifest inode is created inside an exclusive ``0o700`` private
assembly directory with birth mode ``0o000`` (preventing any concurrent same-UID writable open),
sealed to ``0o444`` *before* the file ``fsync`` barrier, and verified for ``nlink == 1`` and
read-only mode before atomic rename into the locked generation store.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.step.generation_lock import (
    open_dir_nofollow,
    rmtree_in_dir_fd,
    verify_dir_fd_identity,
)
from chipcompiler.data.step.generation_verify import (
    MANIFEST_NAME,
    ArtifactEntry,
    ArtifactManifest,
    verify_artifact_entry_file,
)
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.storage.nfs_probe import GenerationCommitError


@dataclass(frozen=True)
class SealedAssembly:
    """Writer-isolated assembly directory ready for atomic publish rename into ``gen_fd``."""

    parent_name: str
    parent_fd: int
    attempt_fd: int
    attempt_id_inode: tuple[int, int]
    manifest: ArtifactManifest
    manifest_sha256: str
    manifest_inode: tuple[int, int]


def _seal_stream_to_private_inode(
    *,
    src_fd: int | None,
    raw_bytes: bytes | None,
    dst_parent_fd: int,
    dst_parent_path: Path,
    leaf: str,
    label: str,
) -> tuple[str, int, tuple[int, int]]:
    """Write bytes into a brand-new ``0o000`` inode, ``fchmod(0o444)`` BEFORE ``fsync``, and
    atomically replace *leaf* inside *dst_parent_fd* (R15-02).
    """
    tmp_name = f".seal.{leaf}.{uuid.uuid4().hex[:10]}"
    dst_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    dst_created = False
    try:
        dst_fd = os.open(tmp_name, dst_flags, 0o000, dir_fd=dst_parent_fd)
        dst_created = True
        hasher = hashlib.sha256()
        size_bytes = 0
        try:
            birth_st = os.fstat(dst_fd)
            if (
                not stat.S_ISREG(birth_st.st_mode)
                or birth_st.st_nlink != 1
                or (birth_st.st_mode & 0o222) != 0
            ):
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Sealed inode birth isolation check failed for '{label}'.",
                    category="concurrency",
                )
            if src_fd is not None:
                while chunk := os.read(src_fd, 1024 * 1024):
                    view = memoryview(chunk)
                    while view:
                        written = os.write(dst_fd, view)
                        view = view[written:]
                    hasher.update(chunk)
                    size_bytes += len(chunk)
            else:
                payload = raw_bytes or b""
                view = memoryview(payload)
                while view:
                    written = os.write(dst_fd, view)
                    view = view[written:]
                hasher.update(payload)
                size_bytes = len(payload)
            # R15-02: Apply read-only 0o444 mode BEFORE the final file durability fsync barrier.
            os.fchmod(dst_fd, 0o444)
            os.fsync(dst_fd)
            post_st = os.fstat(dst_fd)
            if (
                post_st.st_nlink != 1
                or (post_st.st_mode & 0o222) != 0
                or (post_st.st_mode & 0o444) != 0o444
                or post_st.st_size != size_bytes
            ):
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Sealed file '{label}' failed post-fsync immutability verification.",
                    category="concurrency",
                )
        finally:
            os.close(dst_fd)
        os.replace(tmp_name, leaf, src_dir_fd=dst_parent_fd, dst_dir_fd=dst_parent_fd)
        dst_created = False
        os.chmod(dst_parent_path / leaf, 0o444)
        final_st = os.lstat(leaf, dir_fd=dst_parent_fd)
        if (
            stat.S_ISLNK(final_st.st_mode)
            or not stat.S_ISREG(final_st.st_mode)
            or (final_st.st_dev, final_st.st_ino) != (post_st.st_dev, post_st.st_ino)
            or final_st.st_nlink != 1
            or (final_st.st_mode & 0o222) != 0
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Sealed file '{label}' inode/mode diverged after replace.",
                category="concurrency",
            )
        os.fsync(dst_parent_fd)
    except GenerationCommitError:
        if dst_created:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=dst_parent_fd)
        raise
    except OSError as exc:
        if dst_created:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=dst_parent_fd)
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Failed to seal '{label}' read-only (0o444): {exc}",
            category="concurrency",
        ) from exc
    return hasher.hexdigest(), size_bytes, (post_st.st_dev, post_st.st_ino)


def _seal_artifact_into_assembly(
    staging_dir: Path,
    assembly_attempt_dir: Path,
    rel: str,
) -> ArtifactEntry:
    """Copy one staged artifact onto a brand-new private ``0o000 -> 0o444`` inode inside the
    isolated assembly tree (R14-F02 / R15-02).
    """
    parts = rel.split("/")
    src_parent_fd = open_dir_nofollow(
        staging_dir, parts[:-1], create=False, error_cls=GenerationCommitError, category="contract"
    )
    dst_parent_fd = -1
    try:
        dst_parent_fd = open_dir_nofollow(
            assembly_attempt_dir,
            parts[:-1],
            create=True,
            error_cls=GenerationCommitError,
            category="contract",
        )
        dst_parent_path = assembly_attempt_dir
        for part in parts[:-1]:
            dst_parent_path = dst_parent_path / part
        leaf = parts[-1]
        src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        src_fd = os.open(leaf, src_flags, dir_fd=src_parent_fd)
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
                    f"Staged artifact shares a mutable hardlink (nlink={src_st.st_nlink}): {rel}",
                    category="contract",
                )
            digest, size_bytes, (dev, ino) = _seal_stream_to_private_inode(
                src_fd=src_fd,
                raw_bytes=None,
                dst_parent_fd=dst_parent_fd,
                dst_parent_path=dst_parent_path,
                leaf=leaf,
                label=rel,
            )
        finally:
            os.close(src_fd)
    finally:
        if dst_parent_fd >= 0:
            os.close(dst_parent_fd)
        os.close(src_parent_fd)
    return ArtifactEntry(
        relative_path=rel,
        sha256=digest,
        size_bytes=size_bytes,
        dev=dev,
        ino=ino,
    )


def build_sealed_assembly(
    *,
    gen_fd: int,
    generations_root: Path,
    staging_dir: Path,
    step_id: str,
    attempt_id: str,
    writer_generation: int,
    upstream_generation_ids: dict[str, str],
    validated_rels: Sequence[str],
) -> SealedAssembly:
    """Seal all validated artifacts and manifest inside an exclusive ``0o700`` private directory
    under locked ``gen_fd`` so staging-directory FD holders cannot reach publication inodes.
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_name = f".seal.{uuid.uuid4().hex[:16]}"
    parent_fd = -1
    attempt_fd = -1
    try:
        verify_dir_fd_identity(gen_fd, generations_root, error_cls=GenerationCommitError)
        os.mkdir(parent_name, 0o700, dir_fd=gen_fd)
        parent_fd = os.open(parent_name, dir_flags, dir_fd=gen_fd)
        os.fchmod(parent_fd, 0o700)
        os.mkdir(attempt_id, 0o755, dir_fd=parent_fd)
        attempt_fd = os.open(attempt_id, dir_flags, dir_fd=parent_fd)
        attempt_st = os.fstat(attempt_fd)
        attempt_inode = (attempt_st.st_dev, attempt_st.st_ino)
        assembly_attempt_dir = generations_root / parent_name / attempt_id

        entries = [
            _seal_artifact_into_assembly(staging_dir, assembly_attempt_dir, rel)
            for rel in validated_rels
        ]
        manifest = ArtifactManifest(
            schema_version=1,
            step_id=step_id,
            attempt_id=attempt_id,
            writer_generation=writer_generation,
            upstream_generation_ids=upstream_generation_ids,
            files=tuple(entries),
        )
        manifest_bytes = (json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        manifest_sha, _manifest_size, manifest_inode = _seal_stream_to_private_inode(
            src_fd=None,
            raw_bytes=manifest_bytes,
            dst_parent_fd=attempt_fd,
            dst_parent_path=assembly_attempt_dir,
            leaf=MANIFEST_NAME,
            label=f"{attempt_id}/{MANIFEST_NAME}",
        )
        os.fsync(attempt_fd)
        os.fsync(parent_fd)
        return SealedAssembly(
            parent_name=parent_name,
            parent_fd=parent_fd,
            attempt_fd=attempt_fd,
            attempt_id_inode=attempt_inode,
            manifest=manifest,
            manifest_sha256=manifest_sha,
            manifest_inode=manifest_inode,
        )
    except BaseException:
        if attempt_fd >= 0:
            with suppress(OSError):
                os.close(attempt_fd)
        if parent_fd >= 0:
            with suppress(OSError):
                os.close(parent_fd)
        with suppress(OSError, WorkspaceError):
            rmtree_in_dir_fd(
                gen_fd,
                parent_name,
                missing_ok=True,
                error_cls=GenerationCommitError,
            )
        raise


def cleanup_sealed_assembly(gen_fd: int, assembly: SealedAssembly) -> None:
    """Close assembly descriptors and remove the private ``.seal.<uuid>`` wrapper directory."""
    with suppress(OSError):
        os.close(assembly.attempt_fd)
    with suppress(OSError):
        os.close(assembly.parent_fd)
    with suppress(OSError, WorkspaceError):
        rmtree_in_dir_fd(
            gen_fd,
            assembly.parent_name,
            missing_ok=True,
            error_cls=GenerationCommitError,
        )


def verify_published_generation_tree(
    target_dir: Path,
    attempt_id: str,
    final_manifest: ArtifactManifest,
    *,
    expected_manifest_id: tuple[int, int] | None = None,
) -> None:
    """Verify every published file matches sealed manifest, inode, ``nlink == 1`` & mode 0o444."""
    expected_rels = {item.relative_path for item in final_manifest.files}
    observed_rels: set[str] = set()
    target_real = target_dir.resolve()
    for entry_path in sorted(target_dir.rglob("*")):
        if entry_path.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Symlink appeared in published generation '{attempt_id}': {entry_path}",
                category="concurrency",
            )
        resolved = entry_path.resolve()
        if not resolved.is_relative_to(target_real):
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Published entry escapes generation root '{attempt_id}': {entry_path}",
                category="concurrency",
            )
        if entry_path.is_dir():
            continue
        rel = resolved.relative_to(target_real).as_posix()
        if rel == MANIFEST_NAME:
            m_st = entry_path.lstat()
            if (
                not stat.S_ISREG(m_st.st_mode)
                or m_st.st_nlink != 1
                or (m_st.st_mode & 0o222) != 0
                or (
                    expected_manifest_id is not None
                    and (m_st.st_dev, m_st.st_ino) != expected_manifest_id
                )
            ):
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Published manifest inode/mode violated immutability for '{attempt_id}'.",
                    category="concurrency",
                )
            continue
        observed_rels.add(rel)

    if observed_rels != expected_rels:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Published generation '{attempt_id}' file set diverged from sealed manifest.",
            category="concurrency",
        )
    for item in final_manifest.files:
        try:
            verify_artifact_entry_file(target_dir, attempt_id, item, require_sealed_inode=True)
        except WorkspaceError as exc:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published artifact '{item.relative_path}' failed post-rename integrity "
                f"verification for '{attempt_id}': {exc}",
                category="concurrency",
            ) from exc
