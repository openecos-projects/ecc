"""Locked immutable generation commit operations.

Extracted from ``chipcompiler.engine.storage.generations`` to keep modules modular and < 700 L.
Enforces R12-02, R13-02 (post-rename artifact immutability + full manifest verification),
R13-03 (dual-generation COMMIT_UNCERTAIN protection around Head publication), and R15-02
(writer-isolated 0o000->0o444 copy-on-seal before fsync). Reachability GC lives in
``chipcompiler.engine.storage.gc`` and is re-exported here for compatibility.
"""

from __future__ import annotations

import hashlib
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
    snapshot_tree_inodes,
    verify_dir_fd_identity,
)
from chipcompiler.data.step.generation_staging import write_json_in_dir_fd
from chipcompiler.data.step.generation_verify import (
    HEAD_NAME,
    MANIFEST_NAME,
    ArtifactManifest,
    GenerationHead,
    verify_artifact_entry_file,
)
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.storage.gc import (
    _ledger_referenced_generations,
    collect_garbage_locked,
)
from chipcompiler.engine.storage.nfs_probe import GenerationCommitError
from chipcompiler.engine.storage.seal import (
    build_sealed_assembly,
    cleanup_sealed_assembly,
)

if TYPE_CHECKING:
    from chipcompiler.engine.storage.generations import GenerationStore

__all__ = [
    "CommitResult",
    "_ledger_referenced_generations",
    "collect_garbage_locked",
    "commit_generation_locked",
]


@dataclass(frozen=True)
class CommitResult:
    generation_id: str
    generation_dir: Path
    manifest: ArtifactManifest
    head: GenerationHead


def verify_published_generation_tree(
    target_dir: Path,
    attempt_id: str,
    final_manifest: ArtifactManifest,
    *,
    expected_manifest_id: tuple[int, int] | None = None,
    expected_ctimes: Mapping[str, int] | None = None,
) -> None:
    """Verify every published dir (0o555), file, and manifest matches sealed invariants."""
    root_st = target_dir.lstat()
    if (
        stat.S_ISLNK(root_st.st_mode)
        or not stat.S_ISDIR(root_st.st_mode)
        or (root_st.st_mode & 0o222) != 0
    ):
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Published generation root '{attempt_id}' is not sealed read-only (0o555).",
            category="concurrency",
        )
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
            dst = entry_path.lstat()
            if (dst.st_mode & 0o222) != 0:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Published subdirectory '{entry_path}' is writable in '{attempt_id}'.",
                    category="concurrency",
                )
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
                or (
                    expected_ctimes is not None
                    and MANIFEST_NAME in expected_ctimes
                    and m_st.st_ctime_ns != expected_ctimes[MANIFEST_NAME]
                )
            ):
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Published manifest inode/mode/ctime violated immutability: '{attempt_id}'.",
                    category="concurrency",
                )
            continue
        if expected_ctimes is not None and rel in expected_ctimes:
            f_st = entry_path.lstat()
            if f_st.st_ctime_ns != expected_ctimes[rel]:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Published artifact '{rel}' metadata (ctime) mutated before Head write.",
                    category="concurrency",
                )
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


def commit_generation_locked(
    store: GenerationStore,
    attempt_id: str,
    *,
    gen_fd: int,
    writer_generation: int | None = None,
    upstream_generation_ids: Mapping[str, str] | None = None,
    previous_active_generation_id: str | None = None,
    keep_uncertain_for_ledger: bool = False,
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
    staging_root_st = os.fstat(staging_root_fd)
    expected_staging_root_id = (staging_root_st.st_dev, staging_root_st.st_ino)
    expected_staging_attempt_id: tuple[int, int] | None = None
    staging_subtree_ids: dict[tuple[str, ...], tuple[int, int]] | None = None
    assembly = None
    assembly_published = False
    assembly_clean = True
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
        verify_dir_fd_identity(staging_attempt_fd, staging_dir, error_cls=GenerationCommitError)
        sa_st = os.fstat(staging_attempt_fd)
        expected_staging_attempt_id = (sa_st.st_dev, sa_st.st_ino)
        staging_subtree_ids = snapshot_tree_inodes(
            staging_root_fd, attempt_id, error_cls=GenerationCommitError
        )

        # Pass 1 (READ-ONLY full-tree validation — R8-01).
        root_manifest_real = staging_real / MANIFEST_NAME
        validated_rels: list[str] = []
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
                continue
            validated_rels.append(resolved_entry.relative_to(staging_real).as_posix())

        verify_dir_fd_identity(staging_attempt_fd, staging_dir, error_cls=GenerationCommitError)

        # Pass 2 (R14-F02 / R15-02): Copy-on-seal into an exclusive 0o700 private assembly tree
        # under locked gen_fd using 0o000 birth mode -> fchmod(0o444) -> fsync(fd).
        assembly = build_sealed_assembly(
            gen_fd=gen_fd,
            generations_root=store.generations_root,
            staging_dir=staging_dir,
            step_id=store.step_id,
            attempt_id=attempt_id,
            writer_generation=next_writer_gen,
            upstream_generation_ids=dict(upstream_generation_ids or {}),
            validated_rels=validated_rels,
        )
        expected_published_id = assembly.attempt_id_inode
        sealed_manifest_sha256 = assembly.manifest_sha256
        expected_manifest_id = assembly.manifest_inode
        expected_ctimes = assembly.sealed_ctimes

        # Step 4: Atomic rename from private assembly into locked gen_fd + identity fencing.
        verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
        try:
            pre_rename_st = os.stat(attempt_id, dir_fd=assembly.parent_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Sealed assembly directory vanished before commit rename: '{attempt_id}'",
                category="concurrency",
            ) from exc
        if (
            not stat.S_ISDIR(pre_rename_st.st_mode)
            or (pre_rename_st.st_dev, pre_rename_st.st_ino) != expected_published_id
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Sealed assembly identity changed before commit rename for '{attempt_id}'",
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
        os.rename(attempt_id, attempt_id, src_dir_fd=assembly.parent_fd, dst_dir_fd=gen_fd)
        assembly_published = True
        os.fsync(gen_fd)

        # Step 4b (R12-02 / R13-02 / R16-01): Seal published root dir 0o555 + fsync, then
        # re-verify destination directory inode & sealed manifest digest.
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
            if (dst_st.st_dev, dst_st.st_ino) != expected_published_id:
                raise GenerationCommitError(
                    "workspace.revision_conflict",
                    f"Published generation '{attempt_id}' inode mismatch after rename",
                    category="concurrency",
                )
            os.fchmod(dst_dir_fd, 0o555)
            os.fsync(dst_dir_fd)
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
        if assembly is not None:
            assembly_clean = cleanup_sealed_assembly(gen_fd, assembly, published=assembly_published)
        if staging_attempt_fd >= 0:
            os.close(staging_attempt_fd)
        os.close(staging_root_fd)

    if not assembly_clean:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Unexpected foreign entry appeared inside sealed assembly wrapper for '{attempt_id}'.",
            category="concurrency",
        )

    target_dir = store.generations_root / attempt_id

    # Step 5 (R13-03 / R14-F03 / R17-02): Persist COMMIT_UNCERTAIN markers FIRST, then perform
    # final tree, root-inode, manifest, and ctime verification IMMEDIATELY before writing Head
    # so no pre-Head tampering or same-parent rename window exists between verification and Head.
    prior_id = previous_active_generation_id or (
        current_head.active_generation_id if current_head is not None else None
    )
    store.pin_registry.mark_commit_uncertain(attempt_id)
    if prior_id and prior_id != attempt_id:
        store.pin_registry.mark_commit_uncertain(prior_id)

    try:
        verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
        try:
            pre_head_st = os.lstat(attempt_id, dir_fd=gen_fd)
        except FileNotFoundError as exc:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published generation '{attempt_id}' vanished before Head write.",
                category="concurrency",
            ) from exc
        if (
            stat.S_ISLNK(pre_head_st.st_mode)
            or not stat.S_ISDIR(pre_head_st.st_mode)
            or (pre_head_st.st_dev, pre_head_st.st_ino) != expected_published_id
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published generation '{attempt_id}' identity changed before Head write.",
                category="concurrency",
            )
        final_manifest = ArtifactManifest.from_file(target_dir / MANIFEST_NAME)
        if final_manifest.manifest_sha256 != sealed_manifest_sha256:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published manifest digest diverged before Head write for '{attempt_id}'",
                category="concurrency",
            )
        verify_published_generation_tree(
            target_dir,
            attempt_id,
            final_manifest,
            expected_manifest_id=expected_manifest_id,
            expected_ctimes=expected_ctimes,
        )
        verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
        recheck_st = os.lstat(attempt_id, dir_fd=gen_fd)
        if (
            stat.S_ISLNK(recheck_st.st_mode)
            or not stat.S_ISDIR(recheck_st.st_mode)
            or (recheck_st.st_dev, recheck_st.st_ino) != expected_published_id
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published generation '{attempt_id}' moved right before Head write.",
                category="concurrency",
            )
    except BaseException:
        with suppress(OSError, WorkspaceError):
            head_chk = store.read_head()
            if head_chk is None or head_chk.active_generation_id != attempt_id:
                store.pin_registry.clear_commit_uncertain(attempt_id)
        raise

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
    if not keep_uncertain_for_ledger:
        store.pin_registry.clear_commit_uncertain(attempt_id)
        if prior_id and prior_id != attempt_id:
            store.pin_registry.clear_commit_uncertain(prior_id)
    store.pin_registry.mark_active(attempt_id)
    if prior_id and prior_id != attempt_id:
        store.pin_registry.retire_generation(prior_id)

    # R17-03: Inode-bound best-effort removal of superseded mutable staging directory only when
    # both staging root and staging attempt match their verified pre-seal identities.
    if (
        expected_staging_attempt_id is not None
        and staging_subtree_ids is not None
        and expected_staging_attempt_id != expected_published_id
    ):
        with suppress(OSError, WorkspaceError):
            sroot_fd = open_dir_nofollow(
                store.staging_root.parent,
                (store.staging_root.name,),
                create=False,
                error_cls=GenerationCommitError,
                category="contract",
            )
            try:
                cur_sroot_st = os.fstat(sroot_fd)
                if (cur_sroot_st.st_dev, cur_sroot_st.st_ino) == expected_staging_root_id:
                    rmtree_in_dir_fd(
                        sroot_fd,
                        attempt_id,
                        expected_parent_path=store.staging_root,
                        expected_target_id=expected_staging_attempt_id,
                        expected_subtree_ids=staging_subtree_ids,
                        forbidden_ids=frozenset({expected_published_id}),
                        allow_chmod_readonly=False,
                        missing_ok=True,
                        error_cls=GenerationCommitError,
                    )
            finally:
                os.close(sroot_fd)

    return CommitResult(
        generation_id=attempt_id,
        generation_dir=target_dir,
        manifest=final_manifest,
        head=head,
    )
