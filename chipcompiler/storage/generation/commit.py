"""Locked immutable generation commit operations.

Enforces R12-02, R13-02 (post-rename artifact immutability + full manifest verification),
R13-03 (dual-generation COMMIT_UNCERTAIN protection around Head publication), and R15-02
(writer-isolated 0o000->0o444 copy-on-seal before fsync). Reachability GC lives in
``chipcompiler.storage.generation.gc`` and is re-exported here for compatibility.
"""

import hashlib
import os
import stat
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.cleanup import (
    cleanup_committed_staging_dir,
    quiesce_staging_tree,
    rename_dir_noreplace,
    scan_verified_staging_tree,
    unfreeze_staging_tree,
)
from chipcompiler.storage.generation.gc import (
    _ledger_referenced_generations,
    collect_garbage_locked,
)
from chipcompiler.storage.generation.nfs import GenerationCommitError
from chipcompiler.storage.generation.paths import (
    _raise_dir_open_error,
    open_dir_nofollow,
    verify_dir_fd_identity,
)
from chipcompiler.storage.generation.reflink import is_hardlink_projectable_relpath
from chipcompiler.storage.generation.seal import (
    build_sealed_assembly,
    cleanup_sealed_assembly,
)
from chipcompiler.storage.generation.staging import (
    serialize_canonical_json,
    write_json_in_dir_fd,
)
from chipcompiler.storage.generation.verify import (
    HEAD_NAME,
    MANIFEST_NAME,
    ArtifactManifest,
    GenerationHead,
    SealedInodeMode,
    verify_artifact_entry_file,
    verify_generation_head_and_manifest,
)
from chipcompiler.utility.file import default_dir_mode

from .models import CommitResult, GenerationStoreProtocol

__all__ = [
    "CommitResult",
    "_ledger_referenced_generations",
    "collect_garbage_locked",
    "commit_generation_locked",
]


def verify_published_generation_tree(
    target_dir: Path,
    attempt_id: str,
    final_manifest: ArtifactManifest,
    *,
    inode_mode: SealedInodeMode = "new_commit",
    expected_manifest_id: tuple[int, int] | None = None,
    expected_ctimes: Mapping[str, int] | None = None,
    allow_shared_payload: bool = False,
) -> None:
    """Verify every published dir, file, and manifest matches sealed invariants."""
    root_st = target_dir.lstat()
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Published generation root '{attempt_id}' is not a regular directory.",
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
            continue
        rel = resolved.relative_to(target_real).as_posix()
        if rel == MANIFEST_NAME:
            m_st = entry_path.lstat()
            if (
                not stat.S_ISREG(m_st.st_mode)
                or m_st.st_nlink != 1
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
                    f"Published manifest inode/ctime violated immutability: '{attempt_id}'.",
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
            if inode_mode == "prior_generation":
                verify_artifact_entry_file(
                    target_dir,
                    attempt_id,
                    item,
                    inode_mode="prior_generation",
                )
            else:
                verify_artifact_entry_file(
                    target_dir,
                    attempt_id,
                    item,
                    inode_mode=inode_mode,
                    allow_shared_inode=(
                        allow_shared_payload and is_hardlink_projectable_relpath(item.relative_path)
                    ),
                )
        except WorkspaceError as exc:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published artifact '{item.relative_path}' failed post-rename integrity "
                f"verification for '{attempt_id}': {exc}",
                category="concurrency",
            ) from exc


def _head_payload(head: GenerationHead) -> dict[str, object]:
    return {
        "schema_version": head.schema_version,
        "step_id": head.step_id,
        "active_generation_id": head.active_generation_id,
        "writer_generation": head.writer_generation,
        "manifest_sha256": head.manifest_sha256,
        "updated_at": head.updated_at,
    }


def _verify_persisted_head_exact(
    gen_fd: int,
    expected_bytes: bytes,
    expected_inode: tuple[int, int] | None,
    *,
    label: str,
) -> None:
    """Read ``head.json`` via a single ``O_NOFOLLOW`` descriptor and verify inode + exact bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        hfd = os.open(HEAD_NAME, flags, dir_fd=gen_fd)
    except OSError as exc:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Persisted Head '{HEAD_NAME}' unavailable during {label}: {exc}",
            category="concurrency",
        ) from exc
    try:
        hst = os.fstat(hfd)
        if not stat.S_ISREG(hst.st_mode) or (
            expected_inode is not None and (hst.st_dev, hst.st_ino) != expected_inode
        ):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Persisted Head '{HEAD_NAME}' inode diverged during {label}.",
                category="concurrency",
            )
        chunks: list[bytes] = []
        while chunk := os.read(hfd, 65536):
            chunks.append(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(hfd)
    if raw != expected_bytes:
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Persisted Head '{HEAD_NAME}' payload diverged during {label}.",
            category="concurrency",
        )


def _reconcile_diverged_head(
    store: GenerationStoreProtocol,
    gen_fd: int,
    *,
    attempt_id: str,
    published_head: GenerationHead,
    previous_head: GenerationHead | None,
) -> None:
    """Safely reconcile ``head.json`` if generation identity diverged during Head persistence.

    Enforces R20-03: revalidates BOTH exact expected current Head (never overwriting a newer Head)
    and full intact prior generation tree at the replacement fence, then verifies restored Head
    and prior tree afterward. Zero ``os.unlink`` calls; preserves uncertainty on any mismatch.
    """
    if previous_head is None:
        return
    expected_published_bytes = serialize_canonical_json(_head_payload(published_head))
    prior_payload = _head_payload(previous_head)
    expected_prior_bytes = serialize_canonical_json(prior_payload)
    prior_id = previous_head.active_generation_id
    prior_dir = store.generations_root / prior_id

    def _verify_prior_intact() -> None:
        verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
        pst = os.lstat(prior_id, dir_fd=gen_fd)
        if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Prior generation '{prior_id}' is no longer an intact directory.",
                category="concurrency",
            )
        _prior_gen_dir, prior_manifest = verify_generation_head_and_manifest(
            store.step_dir, previous_head, expected_step_id=store.step_id
        )
        verify_published_generation_tree(
            prior_dir,
            prior_id,
            prior_manifest,
            inode_mode="prior_generation",
            allow_shared_payload=True,
        )

    def _pre_restore_fence() -> None:
        verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
        _verify_persisted_head_exact(
            gen_fd,
            expected_published_bytes,
            None,
            label=f"reconciliation of '{attempt_id}'",
        )
        _verify_prior_intact()

    with suppress(OSError, WorkspaceError):
        _pre_restore_fence()
        restored_inode = write_json_in_dir_fd(
            gen_fd,
            HEAD_NAME,
            prior_payload,
            expected_dir_path=store.generations_root,
            pre_replace_check=_pre_restore_fence,
            error_cls=GenerationCommitError,
        )
        _verify_persisted_head_exact(
            gen_fd,
            expected_prior_bytes,
            restored_inode,
            label=f"post-reconciliation restore of '{prior_id}'",
        )
        _verify_prior_intact()


def commit_generation_locked(
    store: GenerationStoreProtocol,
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
    if previous_active_generation_id is not None and (
        current_head is None or current_head.active_generation_id != previous_active_generation_id
    ):
        observed_id = current_head.active_generation_id if current_head is not None else None
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Persistent Head CAS mismatch: expected active='{previous_active_generation_id}', "
            f"observed='{observed_id}'.",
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
    expected_staging_attempt_id: tuple[int, int] | None = None
    staging_subtree_ids: dict[tuple[str, ...], tuple[int, int]] | None = None
    frozen_staging_dirs: dict[tuple[str, ...], tuple[int, int]] = {}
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

        # Pass 1 (READ-ONLY fd-bound quiescence, full-tree validation & SHA-256 snapshot).
        frozen_staging_dirs = quiesce_staging_tree(staging_attempt_fd)
        (
            staging_subtree_ids,
            staging_dir_snapshots,
            staging_file_snapshots,
            validated_rels,
        ) = scan_verified_staging_tree(staging_attempt_fd)
        verify_dir_fd_identity(staging_attempt_fd, staging_dir, error_cls=GenerationCommitError)

        # Pass 2 (R14-F02 / R15-02 / R18-01 / R18-03): Copy-on-seal into an exclusive 0o700
        # private assembly tree under locked gen_fd, reading strictly via staging_attempt_fd.
        assert expected_staging_attempt_id is not None and staging_subtree_ids is not None
        assembly = build_sealed_assembly(
            gen_fd=gen_fd,
            generations_root=store.generations_root,
            staging_dir=staging_dir,
            staging_attempt_fd=staging_attempt_fd,
            expected_staging_attempt_id=expected_staging_attempt_id,
            staging_subtree_ids=staging_subtree_ids,
            staging_dir_snapshots=staging_dir_snapshots,
            staging_file_snapshots=staging_file_snapshots,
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
        rename_dir_noreplace(
            attempt_id,
            attempt_id,
            src_dir_fd=assembly.parent_fd,
            dst_dir_fd=gen_fd,
            attempt_id=attempt_id,
        )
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
            os.fchmod(dst_dir_fd, default_dir_mode())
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
            if frozen_staging_dirs:
                unfreeze_staging_tree(staging_attempt_fd, frozen_staging_dirs)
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

    def _verify_generation_ready_for_head() -> ArtifactManifest:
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
        manifest_now = ArtifactManifest.from_file(target_dir / MANIFEST_NAME)
        if manifest_now.manifest_sha256 != sealed_manifest_sha256:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published manifest digest diverged before Head write for '{attempt_id}'",
                category="concurrency",
            )
        verify_published_generation_tree(
            target_dir,
            attempt_id,
            manifest_now,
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
        return manifest_now

    head = GenerationHead(
        schema_version=1,
        step_id=store.step_id,
        active_generation_id=attempt_id,
        writer_generation=next_writer_gen,
        manifest_sha256=sealed_manifest_sha256,
        updated_at=time.time(),
    )
    head_payload = _head_payload(head)
    expected_head_bytes = serialize_canonical_json(head_payload)
    final_manifest_box: list[ArtifactManifest] = []

    def _pre_replace_head_fence() -> None:
        final_manifest_box.clear()
        final_manifest_box.append(_verify_generation_ready_for_head())

    def _published_tree_still_valid() -> bool:
        try:
            _verify_generation_ready_for_head()
            return True
        except (OSError, WorkspaceError):
            return False

    try:
        final_manifest_box.append(_verify_generation_ready_for_head())
        written_head_inode = write_json_in_dir_fd(
            gen_fd,
            HEAD_NAME,
            head_payload,
            expected_dir_path=store.generations_root,
            pre_replace_check=_pre_replace_head_fence,
            error_cls=GenerationCommitError,
        )
    except BaseException as exc:
        diverged_during_persist = False
        with suppress(OSError, WorkspaceError):
            head_chk = store.read_head()
            if head_chk is None or head_chk.active_generation_id != attempt_id:
                store.pin_registry.clear_commit_uncertain(attempt_id)
            elif not _published_tree_still_valid():
                diverged_during_persist = True
                _reconcile_diverged_head(
                    store,
                    gen_fd,
                    attempt_id=attempt_id,
                    published_head=head,
                    previous_head=current_head,
                )
        if diverged_during_persist:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published generation '{attempt_id}' diverged during Head persistence: {exc}",
                category="concurrency",
            ) from exc
        raise

    # R18-02 / R20-01 / R20-02: Verify exact persisted head.json descriptor+bytes AND complete
    # sealed generation tree (manifest, inodes, ctimes, checksums) before retiring prior Head.
    verify_dir_fd_identity(gen_fd, store.generations_root, error_cls=GenerationCommitError)
    _verify_persisted_head_exact(
        gen_fd,
        expected_head_bytes,
        written_head_inode,
        label=f"commit of '{attempt_id}'",
    )
    if not _published_tree_still_valid():
        _reconcile_diverged_head(
            store,
            gen_fd,
            attempt_id=attempt_id,
            published_head=head,
            previous_head=current_head,
        )
        raise GenerationCommitError(
            "workspace.revision_conflict",
            f"Published generation '{attempt_id}' diverged during Head persistence.",
            category="concurrency",
        )
    _verify_persisted_head_exact(
        gen_fd,
        expected_head_bytes,
        written_head_inode,
        label=f"post-tree verification of '{attempt_id}'",
    )

    final_manifest = final_manifest_box[-1]
    if not keep_uncertain_for_ledger:
        store.pin_registry.clear_commit_uncertain(attempt_id)
        if prior_id and prior_id != attempt_id:
            store.pin_registry.clear_commit_uncertain(prior_id)
    store.pin_registry.mark_active(attempt_id)
    if prior_id and prior_id != attempt_id:
        store.pin_registry.retire_generation(prior_id)

    # Best-effort post-commit cleanup of .staging/<attempt_id> using the exact verified
    # staging root and subtree inodes (foreign directories planted at .staging/<id> survive).
    published_inodes: set[tuple[int, int]] = {expected_published_id, expected_manifest_id}
    for entry in final_manifest.files:
        if entry.dev is not None and entry.ino is not None:
            published_inodes.add((entry.dev, entry.ino))
    cleanup_committed_staging_dir(
        store.staging_root,
        attempt_id,
        expected_target_id=expected_staging_attempt_id,
        expected_subtree_ids=staging_subtree_ids,
        forbidden_ids=published_inodes,
    )
    return CommitResult(
        generation_id=attempt_id,
        generation_dir=target_dir,
        manifest=final_manifest,
        head=head,
    )
