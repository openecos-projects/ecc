"""Locked immutable generation commit and reachability garbage-collection operations.

Extracted from ``chipcompiler.engine.storage.generations`` to keep modules modular and < 700 L.
Enforces R12-02, R13-01 (inode-bound GC claim), R13-02 (post-rename artifact immutability +
full manifest verification), and R13-03 (dual-generation COMMIT_UNCERTAIN protection around Head
publication).
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from chipcompiler.data.step.generation_lock import (
    _raise_dir_open_error,
    open_dir_nofollow,
    rmtree_in_dir_fd,
    verify_dir_fd_identity,
)
from chipcompiler.data.step.generation_staging import write_json_in_dir_fd
from chipcompiler.data.step.generation_verify import (
    HEAD_NAME,
    MANIFEST_NAME,
    ArtifactEntry,
    ArtifactManifest,
    GenerationHead,
    verify_artifact_entry_file,
    verify_generation_head_and_manifest,
)
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.storage.nfs_probe import (
    GenerationCommitError,
    _fsync_file,
    _sha256_file,
)

if TYPE_CHECKING:
    from chipcompiler.engine.storage.generations import GenerationStore


@dataclass(frozen=True)
class CommitResult:
    generation_id: str
    generation_dir: Path
    manifest: ArtifactManifest
    head: GenerationHead


def _verify_published_generation_tree(
    target_dir: Path,
    attempt_id: str,
    final_manifest: ArtifactManifest,
) -> None:
    """Verify every published file matches the sealed manifest with zero unmanifested additions."""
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
            verify_artifact_entry_file(target_dir, attempt_id, item)
        except WorkspaceError as exc:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published artifact '{item.relative_path}' failed post-rename integrity "
                f"verification for '{attempt_id}': {exc}",
                category="concurrency",
            ) from exc


def commit_generation_locked(
    store: GenerationStore,
    attempt_id: str,
    *,
    gen_fd: int,
    writer_generation: int | None = None,
    upstream_generation_ids: Mapping[str, str] | None = None,
    previous_active_generation_id: str | None = None,
) -> CommitResult:
    """Execute the 5-step immutable generation commit under the held store lock."""
    verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
    current_head = store.read_head()
    if (
        previous_active_generation_id is not None
        and current_head is not None
        and current_head.active_generation_id != previous_active_generation_id
    ):
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Persistent Head CAS mismatch: expected active='{previous_active_generation_id}', "
            f"observed='{current_head.active_generation_id}'.",
            category="concurrency",
        )
    next_writer_gen = (
        writer_generation
        if writer_generation is not None
        else ((current_head.writer_generation + 1) if current_head is not None else 1)
    )
    if (
        current_head is not None
        and writer_generation is not None
        and next_writer_gen <= current_head.writer_generation
    ):
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Fenced stale writer_generation={writer_generation} "
            f"<= current={current_head.writer_generation}.",
            category="concurrency",
        )

    if store.staging_root.is_symlink():
        raise GenerationCommitError(
            "artifact.symlink_forbidden",
            f"Staging root is a symlink: {store.staging_root}",
            category="contract",
        )
    staging_dir = store.staging_root / attempt_id
    if staging_dir.is_symlink():
        raise GenerationCommitError(
            "artifact.symlink_forbidden",
            f"Staging directory is a symlink: {staging_dir}",
            category="contract",
        )
    if not staging_dir.is_dir():
        raise GenerationCommitError(
            "artifact.staging_missing",
            f"Staging directory missing for attempt '{attempt_id}'",
            category="engine_internal",
        )
    staging_root_real = store.staging_root.resolve()
    staging_real = staging_dir.resolve()
    if staging_real.parent != staging_root_real:
        raise GenerationCommitError(
            "artifact.symlink_forbidden",
            f"Staging directory escapes staging root: {staging_dir}",
            category="contract",
        )
    if store.generations_root.is_symlink():
        raise GenerationCommitError(
            "artifact.symlink_forbidden",
            f"Generations root is a symlink: {store.generations_root}",
            category="contract",
        )

    # R12-02: Anchor BOTH staging parent and staging attempt directory FDs BEFORE Pass 1.
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        staging_root_fd = open_dir_nofollow(
            store.staging_root.parent,
            (store.staging_root.name,),
            create=False,
            error_cls=GenerationCommitError,
            category="contract",
        )
    except FileNotFoundError as exc:
        raise GenerationCommitError(
            "artifact.staging_missing",
            f"Staging root missing for attempt '{attempt_id}'",
            category="engine_internal",
        ) from exc

    staging_attempt_fd = -1
    try:
        try:
            staging_attempt_fd = os.open(attempt_id, dir_flags, dir_fd=staging_root_fd)
        except FileNotFoundError as exc:
            raise GenerationCommitError(
                "artifact.staging_missing",
                f"Staging directory missing for attempt '{attempt_id}'",
                category="engine_internal",
            ) from exc
        except OSError as exc:
            _raise_dir_open_error(
                exc,
                attempt_id,
                path_for_lstat=attempt_id,
                dir_fd=staging_root_fd,
                error_cls=GenerationCommitError,
                category="contract",
            )
        staging_attempt_st = os.fstat(staging_attempt_fd)
        expected_staging_id = (staging_attempt_st.st_dev, staging_attempt_st.st_ino)
        verify_dir_fd_identity(staging_attempt_fd, staging_dir, error_cls=GenerationCommitError)

        # Pass 1 (READ-ONLY full-tree validation — R8-01).
        root_manifest_real = staging_real / MANIFEST_NAME
        preexisting_root_manifest: Path | None = None
        validated_files: list[tuple[Path, str, os.stat_result]] = []
        for entry_path in sorted(staging_dir.rglob("*")):
            if entry_path.is_symlink():
                raise GenerationCommitError(
                    "artifact.symlink_forbidden",
                    f"Symlink forbidden inside immutable generation: {entry_path}",
                    category="contract",
                )
            resolved_entry = entry_path.resolve()
            if not resolved_entry.is_relative_to(staging_real):
                raise GenerationCommitError(
                    "artifact.symlink_forbidden",
                    f"Staged entry escapes staging root: {entry_path}",
                    category="contract",
                )
            if entry_path.is_dir():
                continue
            if not entry_path.is_file():
                raise GenerationCommitError(
                    "artifact.unsupported_file_type",
                    f"Non-regular file forbidden inside immutable generation: {entry_path}",
                    category="contract",
                )
            st = entry_path.lstat()
            if st.st_nlink > 1:
                raise GenerationCommitError(
                    "artifact.shared_inode_forbidden",
                    f"Staged artifact shares a mutable hardlink "
                    f"(nlink={st.st_nlink}): {entry_path}",
                    category="contract",
                )
            if resolved_entry == root_manifest_real:
                preexisting_root_manifest = entry_path
                continue
            rel = resolved_entry.relative_to(staging_real).as_posix()
            validated_files.append((entry_path, rel, st))

        verify_dir_fd_identity(staging_attempt_fd, staging_dir, error_cls=GenerationCommitError)

        # Pass 2: Remove pre-existing root manifest, seal artifacts read-only (0o444), fsync & hash.
        if preexisting_root_manifest is not None:
            os.unlink(MANIFEST_NAME, dir_fd=staging_attempt_fd)

        entries: list[ArtifactEntry] = []
        for file_path, rel, st in validated_files:
            with suppress(OSError):
                if stat.S_IMODE(st.st_mode) != 0o444:
                    os.chmod(file_path, 0o444)
            _fsync_file(file_path)
            post_st = file_path.lstat()
            entries.append(
                ArtifactEntry(
                    relative_path=rel,
                    sha256=_sha256_file(file_path),
                    size_bytes=post_st.st_size,
                    dev=post_st.st_dev,
                    ino=post_st.st_ino,
                )
            )

        manifest = ArtifactManifest(
            schema_version=1,
            step_id=store.step_id,
            attempt_id=attempt_id,
            writer_generation=next_writer_gen,
            upstream_generation_ids=dict(upstream_generation_ids or {}),
            files=tuple(entries),
        )
        manifest_path = staging_dir / MANIFEST_NAME
        manifest_bytes = (json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        sealed_manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        if manifest_path.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Manifest target is a symlink: {manifest_path}",
                category="contract",
            )
        try:
            os.lstat(MANIFEST_NAME, dir_fd=staging_attempt_fd)
        except FileNotFoundError:
            pass
        else:
            raise GenerationCommitError(
                "artifact.manifest_exists",
                f"Unexpected pre-existing manifest after validation: {manifest_path}",
                category="contract",
            )
        mfd = os.open(
            MANIFEST_NAME,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o444,
            dir_fd=staging_attempt_fd,
        )
        try:
            with os.fdopen(mfd, "wb") as mfh:
                mfh.write(manifest_bytes)
                mfh.flush()
                os.fsync(mfh.fileno())
        except Exception:
            with suppress(OSError):
                os.unlink(MANIFEST_NAME, dir_fd=staging_attempt_fd)
            raise

        os.fsync(staging_attempt_fd)

        # Step 4: Atomic rename into locked gen_fd + identity fencing (R11-02 / R12-02).
        verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
        verify_dir_fd_identity(staging_root_fd, store.staging_root, error_cls=GenerationCommitError)
        try:
            pre_rename_st = os.stat(attempt_id, dir_fd=staging_root_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Staged directory vanished before commit rename: '{attempt_id}'",
                category="concurrency",
            ) from exc
        if (
            not stat.S_ISDIR(pre_rename_st.st_mode)
            or (pre_rename_st.st_dev, pre_rename_st.st_ino) != expected_staging_id
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Staged directory identity changed before commit rename for '{attempt_id}'",
                category="concurrency",
            )
        try:
            os.stat(attempt_id, dir_fd=gen_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise GenerationCommitError(
                "artifact.generation_exists",
                f"Generation '{attempt_id}' already exists; generations are immutable.",
                category="concurrency",
            )
        os.rename(attempt_id, attempt_id, src_dir_fd=staging_root_fd, dst_dir_fd=gen_fd)
        os.fsync(gen_fd)

        # Step 4b (R12-02 / R13-02): Re-verify destination directory inode, sealed manifest digest,
        # AND every published artifact entry against the sealed manifest BEFORE publishing Head!
        verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
        try:
            dst_dir_fd = os.open(attempt_id, dir_flags, dir_fd=gen_fd)
        except OSError as exc:
            _raise_dir_open_error(
                exc,
                attempt_id,
                path_for_lstat=attempt_id,
                dir_fd=gen_fd,
                error_cls=GenerationCommitError,
                category="concurrency",
            )
        try:
            dst_st = os.fstat(dst_dir_fd)
            if (dst_st.st_dev, dst_st.st_ino) != expected_staging_id:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Published generation '{attempt_id}' inode mismatch after rename",
                    category="concurrency",
                )
            pub_mfd = os.open(
                MANIFEST_NAME,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=dst_dir_fd,
            )
            with os.fdopen(pub_mfd, "rb") as pmf:
                published_manifest_bytes = pmf.read()
            published_sha = hashlib.sha256(published_manifest_bytes).hexdigest()
            if published_sha != sealed_manifest_sha256:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Published manifest digest mismatch for '{attempt_id}': "
                    f"expected {sealed_manifest_sha256}, observed {published_sha}",
                    category="concurrency",
                )
        finally:
            os.close(dst_dir_fd)
    finally:
        if staging_attempt_fd >= 0:
            os.close(staging_attempt_fd)
        os.close(staging_root_fd)

    target_dir = store.generations_root / attempt_id
    verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
    final_manifest = ArtifactManifest.from_file(target_dir / MANIFEST_NAME)
    if final_manifest.manifest_sha256 != sealed_manifest_sha256:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Published manifest digest diverged before Head write for '{attempt_id}'",
            category="concurrency",
        )
    _verify_published_generation_tree(target_dir, attempt_id, final_manifest)
    verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)

    # Step 5 (R13-03): Durably protect BOTH candidate and prior active generations with
    # COMMIT_UNCERTAIN markers BEFORE replacing Head so an I/O/fsync failure after os.replace
    # NEVER allows GC to delete the ledger's recoverable prior generation!
    prior_id = previous_active_generation_id or (
        current_head.active_generation_id if current_head is not None else None
    )
    store.pin_registry.mark_commit_uncertain(attempt_id)
    if prior_id and prior_id != attempt_id:
        store.pin_registry.mark_commit_uncertain(prior_id)

    head = GenerationHead(
        schema_version=1,
        step_id=store.step_id,
        active_generation_id=attempt_id,
        writer_generation=next_writer_gen,
        manifest_sha256=sealed_manifest_sha256,
        updated_at=time.time(),
    )
    write_json_in_dir_fd(
        gen_fd,
        HEAD_NAME,
        {
            "schema_version": head.schema_version,
            "step_id": head.step_id,
            "active_generation_id": head.active_generation_id,
            "writer_generation": head.writer_generation,
            "manifest_sha256": head.manifest_sha256,
            "updated_at": head.updated_at,
        },
        expected_dir_path=store.generations_root,
        error_cls=GenerationCommitError,
    )
    # Head replacement + directory fsync succeeded durably: clear uncertain markers & retire prior.
    store.pin_registry.clear_commit_uncertain(attempt_id)
    if prior_id and prior_id != attempt_id:
        store.pin_registry.clear_commit_uncertain(prior_id)
    store.pin_registry.mark_active(attempt_id)
    if prior_id and prior_id != attempt_id:
        store.pin_registry.retire_generation(prior_id)

    return CommitResult(
        generation_id=attempt_id,
        generation_dir=target_dir,
        manifest=final_manifest,
        head=head,
    )


def collect_garbage_locked(store: GenerationStore, gen_fd: int) -> tuple[list[str], list[str]]:
    """3-class reachability GC anchored to locked ``gen_fd`` and enumerated target inodes
    (F02 / R12-02 / R13-01).
    """
    verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
    candidates: list[tuple[str, tuple[int, int]]] = []
    for entry_name in sorted(os.listdir(gen_fd)):
        if entry_name.startswith("."):
            continue
        try:
            entry_st = os.lstat(entry_name, dir_fd=gen_fd)
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(entry_st.st_mode) and not stat.S_ISLNK(entry_st.st_mode):
            candidates.append((entry_name, (entry_st.st_dev, entry_st.st_ino)))
    all_gen_ids = [name for name, _inode in candidates]
    if not candidates:
        return [], []

    try:
        head = store.read_head()
        if head is None:
            return [], all_gen_ids
        verify_generation_head_and_manifest(
            store.step_dir,
            head,
            expected_step_id=store.step_id,
        )
    except WorkspaceError:
        return [], all_gen_ids

    verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
    protected = store.pin_registry.protected_generations()
    for gen_id in protected:
        m_path = store.generations_root / gen_id / MANIFEST_NAME
        if m_path.is_symlink():
            return [], all_gen_ids
        if m_path.exists():
            try:
                ArtifactManifest.from_file(m_path)
            except WorkspaceError:
                return [], all_gen_ids

    deleted: list[str] = []
    retained: list[str] = []
    for gen_id, expected_target_id in candidates:
        if gen_id in protected:
            retained.append(gen_id)
            continue
        if not store.pin_registry.try_claim_for_deletion(gen_id):
            retained.append(gen_id)
            continue
        try:
            verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
            rmtree_in_dir_fd(
                gen_fd,
                gen_id,
                expected_parent_path=store.generations_root,
                expected_target_id=expected_target_id,
                error_cls=GenerationCommitError,
            )
        except BaseException:
            store.pin_registry.abort_deletion_claim(gen_id)
            raise
        store.pin_registry.finalize_deleted(gen_id)
        deleted.append(gen_id)

    return deleted, retained
