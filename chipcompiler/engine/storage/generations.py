"""ADR-D2 Pure Immutable Generation Storage, Persistent Head CAS, NFS Probe, Cross-Process ReaderPin
& Reachability GC.

Implementation is cleanly modularized across:
- ``nfs_probe.py``: NFS mount capability probe & durable metadata helpers
- ``pin_registry.py``: Cross-process ``ReaderPinRegistry`` & ``COMMIT_UNCERTAIN`` markers
- ``commit.py``: Locked 5-step commit & inode-bound reachability GC
- ``generations.py``: Public ``GenerationStore``, ``PinnedStepSnapshot``, ``ArtifactResolver``,
  and ``evaluate_resume_eligibility`` facade (re-exporting all public symbols).
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.step.generation_verify import (
    HEAD_NAME,
    MANIFEST_NAME,
    ArtifactEntry,
    ArtifactManifest,
    GenerationHead,
    checked_generation_dir,
    ensure_subdir_nofollow,
    read_generation_head,
    validate_single_component,
    verify_artifact_entry_file,
    verify_generation_head_and_manifest,
)
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.engine.storage.commit import (
    CommitResult,
    collect_garbage_locked,
    commit_generation_locked,
)
from chipcompiler.engine.storage.nfs_probe import (
    PINS_DIR_NAME,
    UNCERTAIN_DIR_NAME,
    GenerationCommitError,
    NfsCapabilityReport,
    _cross_process_store_lock,
    _ensure_no_symlink_components,
    _fsync_dir,
    _fsync_file,
    _normalize_artifact_relpath,
    _sha256_file,
    _validate_generation_id,
    _write_json_durable,
    probe_nfs_lock_capability,
)
from chipcompiler.engine.storage.pin_registry import ReaderPin, ReaderPinRegistry

__all__ = [
    "HEAD_NAME",
    "MANIFEST_NAME",
    "PINS_DIR_NAME",
    "UNCERTAIN_DIR_NAME",
    "ArtifactEntry",
    "ArtifactManifest",
    "ArtifactResolver",
    "CommitResult",
    "GenerationCommitError",
    "GenerationHead",
    "GenerationStore",
    "NfsCapabilityReport",
    "PinnedStepSnapshot",
    "ReaderPin",
    "ReaderPinRegistry",
    "ResumeDecision",
    "_cross_process_store_lock",
    "_ensure_no_symlink_components",
    "_fsync_dir",
    "_fsync_file",
    "_normalize_artifact_relpath",
    "_sha256_file",
    "_validate_generation_id",
    "_write_json_durable",
    "evaluate_resume_eligibility",
    "pin_step_artifact",
    "pin_step_generation",
    "probe_nfs_lock_capability",
    "resolve_step_artifact",
]


class GenerationStore:
    """Pure Immutable Generation Store for one step directory (ADR-D2, P0-N04)."""

    def __init__(
        self,
        step_dir: Path,
        step_id: str,
        *,
        pin_registry: ReaderPinRegistry | None = None,
    ) -> None:
        self.step_dir = step_dir
        self.step_id = step_id
        self.staging_root = step_dir / ".staging"
        self.generations_root = step_dir / ".generations"
        self.quarantine_root = step_dir / ".quarantine"
        self.head_path = self.generations_root / HEAD_NAME
        self.pin_registry = pin_registry or ReaderPinRegistry(self.generations_root)
        self.pin_registry.bind_generations_root(self.generations_root)

    def read_head(self) -> GenerationHead | None:
        """Read persistent authoritative Head from `.generations/head.json`."""
        return read_generation_head(self.step_dir)

    def ensure_write_safe(
        self,
        *,
        proc_mounts_text: str | None = None,
        has_distributed_mutex: bool = False,
    ) -> None:
        probe = probe_nfs_lock_capability(
            self.step_dir,
            proc_mounts_text=proc_mounts_text,
            has_distributed_mutex=has_distributed_mutex,
        )
        if not probe.has_cross_host_flock:
            raise GenerationCommitError(
                "storage.nfs_lock_unsupported",
                probe.reason or "NFS lock mode does not provide cross-host mutual exclusion.",
                category="concurrency",
            )

    def prepare_staging(
        self,
        attempt_id: str,
        *,
        proc_mounts_text: str | None = None,
        has_distributed_mutex: bool = False,
    ) -> Path:
        safe_attempt_id = _validate_generation_id(attempt_id, label="attempt_id")
        self.ensure_write_safe(
            proc_mounts_text=proc_mounts_text,
            has_distributed_mutex=has_distributed_mutex,
        )
        staging_dir = ensure_subdir_nofollow(
            self.step_dir,
            (".staging", safe_attempt_id),
            error_cls=GenerationCommitError,
            category="contract",
        )
        if staging_dir.resolve().parent != self.staging_root.resolve():
            raise GenerationCommitError(
                "artifact.path_traversal",
                f"Staging directory escapes staging root: {staging_dir}",
                category="contract",
            )
        return staging_dir

    def tool_result_path(self, attempt_id: str, pass_id: str, invocation_id: str) -> Path:
        safe_attempt_id = _validate_generation_id(attempt_id, label="attempt_id")
        safe_pass_id = validate_single_component(
            pass_id,
            label="pass_id",
            error_cls=GenerationCommitError,
            category="contract",
        )
        safe_invocation_id = validate_single_component(
            invocation_id,
            label="invocation_id",
            error_cls=GenerationCommitError,
            category="contract",
        )
        target_dir = ensure_subdir_nofollow(
            self.step_dir,
            (".staging", safe_attempt_id, "tools", safe_pass_id, safe_invocation_id),
            error_cls=GenerationCommitError,
            category="contract",
        )
        return target_dir / "tool-result.v1.json"

    def commit_generation(
        self,
        attempt_id: str,
        *,
        writer_generation: int | None = None,
        upstream_generation_ids: Mapping[str, str] | None = None,
        previous_active_generation_id: str | None = None,
        proc_mounts_text: str | None = None,
        has_distributed_mutex: bool = False,
        keep_uncertain_for_ledger: bool = False,
    ) -> CommitResult:
        """Execute strict 5-step immutable generation commit with persistent Head CAS."""
        safe_attempt_id = _validate_generation_id(attempt_id, label="attempt_id")
        safe_prev_id = (
            _validate_generation_id(
                previous_active_generation_id,
                label="previous_active_generation_id",
            )
            if previous_active_generation_id is not None
            else None
        )
        self.ensure_write_safe(
            proc_mounts_text=proc_mounts_text,
            has_distributed_mutex=has_distributed_mutex,
        )
        if self.generations_root.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Generations root is a symlink: {self.generations_root}",
                category="contract",
            )
        with _cross_process_store_lock(self.generations_root, create=True) as gen_fd:
            assert gen_fd is not None
            return commit_generation_locked(
                self,
                safe_attempt_id,
                gen_fd=gen_fd,
                writer_generation=writer_generation,
                upstream_generation_ids=upstream_generation_ids,
                previous_active_generation_id=safe_prev_id,
                keep_uncertain_for_ledger=keep_uncertain_for_ledger,
            )

    def quarantine_staging(self, attempt_id: str) -> Path:
        """Isolate failed attempt's diagnostics/repro metadata without polluting active Head."""
        safe_attempt_id = _validate_generation_id(attempt_id, label="attempt_id")
        if self.quarantine_root.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Quarantine root is a symlink: {self.quarantine_root}",
                category="contract",
            )
        q_dir = self.quarantine_root / safe_attempt_id
        q_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = self.staging_root / safe_attempt_id
        if not staging_dir.is_symlink() and staging_dir.is_dir():
            tools_src = staging_dir / "tools"
            if not tools_src.is_symlink() and tools_src.is_dir():
                tools_dst = q_dir / "tools"
                if tools_dst.exists():
                    shutil.rmtree(tools_dst)
                shutil.copytree(tools_src, tools_dst)
            shutil.rmtree(staging_dir, ignore_errors=True)
        return q_dir

    def collect_garbage(self) -> tuple[list[str], list[str]]:
        """3-class reachability GC across memory & persistent disk pin/head/uncertain state."""
        if self.generations_root.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Generations root is a symlink: {self.generations_root}",
                category="contract",
            )
        if not self.generations_root.is_dir():
            return [], []
        with _cross_process_store_lock(self.generations_root, create=False) as gen_fd:
            if gen_fd is None:
                return [], []
            return collect_garbage_locked(self, gen_fd)

    @contextmanager
    def pin_active_generation(
        self, reader_instance_id: str
    ) -> Iterator[tuple[GenerationHead, Path] | None]:
        """Hold a cross-process ReaderPin on active Generation Head during artifact reads."""
        head = self.read_head()
        if head is None:
            yield None
            return
        pin = self.pin_registry.acquire_pin(
            head.active_generation_id,
            reader_instance_id=reader_instance_id,
        )
        try:
            yield head, (self.generations_root / head.active_generation_id).resolve()
        finally:
            self.pin_registry.release_pin(pin)


class PinnedStepSnapshot:
    """Coherent single-generation read view bound to one verified Head and ReaderPin (R6-06)."""

    def __init__(
        self,
        step_dir: Path,
        store: GenerationStore,
        head: GenerationHead | None,
    ) -> None:
        self._step_dir = step_dir
        self._store = store
        self.head = head
        self._resolver = ArtifactResolver(store) if head is not None else None

    def resolve(self, relative_path: str, *, required: bool = True) -> Path | None:
        if self.head is None or self._resolver is None:
            return self._step_dir / relative_path
        try:
            return self._resolver.resolve(
                self.head.active_generation_id,
                relative_path,
                expected_head=self.head,
            )
        except WorkspaceError as exc:
            if not required and exc.code == "artifact.missing":
                return None
            raise


@contextmanager
def pin_step_generation(
    step_dir: Path,
    step_id: str = "step",
    *,
    reader_instance_id: str | None = None,
) -> Iterator[PinnedStepSnapshot]:
    """Hold ONE cross-process ReaderPin on a single verified Generation across artifact reads."""
    store = GenerationStore(step_dir, step_id)
    head = store.read_head()
    if head is None:
        yield PinnedStepSnapshot(step_dir, store, head=None)
        return
    pin = store.pin_registry.acquire_pin(
        head.active_generation_id,
        reader_instance_id=reader_instance_id or f"pin:{os.getpid()}",
    )
    try:
        resolver = ArtifactResolver(store)
        resolver.verify_head_manifest(head)
        yield PinnedStepSnapshot(step_dir, store, head=head)
    finally:
        store.pin_registry.release_pin(pin)


@contextmanager
def pin_step_artifact(
    step_dir: Path,
    relative_path: str,
    step_id: str = "step",
    *,
    reader_instance_id: str | None = None,
    required: bool = True,
) -> Iterator[Path | None]:
    """Hold a cross-process ReaderPin across the full lifetime of an artifact read (P0-N04)."""
    with pin_step_generation(
        step_dir,
        step_id,
        reader_instance_id=reader_instance_id,
    ) as snap:
        yield snap.resolve(relative_path, required=required)


def resolve_step_artifact(
    step_dir: Path,
    relative_path: str,
    step_id: str = "step",
    *,
    reader_instance_id: str | None = None,
) -> Path:
    """Resolve a step artifact through active Generation Head (fail-closed when Head exists)."""
    with pin_step_artifact(
        step_dir,
        relative_path,
        step_id,
        reader_instance_id=reader_instance_id or f"resolve:{os.getpid()}",
    ) as resolved:
        if resolved is None:
            raise WorkspaceError(
                "artifact.missing",
                f"Required artifact '{relative_path}' could not be resolved.",
                category="domain_gate",
            )
        return resolved


class ArtifactResolver:
    """Single read-only binding interface resolving artifacts against a pinned generation_id."""

    def __init__(self, store: GenerationStore) -> None:
        self._store = store

    def _checked_generation_dir(self, generation_id: str) -> Path:
        return checked_generation_dir(self._store.generations_root, generation_id)

    def verify_head_manifest(self, head: GenerationHead) -> ArtifactManifest:
        """Load and strictly verify that a Generation manifest matches its pinned Head (R6-06)."""
        _gen_dir, manifest = verify_generation_head_and_manifest(
            self._store.step_dir,
            head,
            expected_step_id=self._store.step_id,
        )
        return manifest

    def _verify_entry_file(self, gen_dir: Path, generation_id: str, entry: ArtifactEntry) -> Path:
        return verify_artifact_entry_file(gen_dir, generation_id, entry)

    def resolve(
        self,
        generation_id: str,
        relative_path: str,
        *,
        expected_head: GenerationHead | None = None,
    ) -> Path:
        if expected_head is not None:
            if generation_id != expected_head.active_generation_id:
                raise WorkspaceError(
                    "artifact.corrupt_or_stale",
                    (
                        f"Requested generation '{generation_id}' does not match "
                        f"expected head '{expected_head.active_generation_id}'."
                    ),
                    category="concurrency",
                )
            gen_dir, manifest = verify_generation_head_and_manifest(
                self._store.step_dir,
                expected_head,
                expected_step_id=self._store.step_id,
            )
        else:
            gen_dir = self._checked_generation_dir(generation_id)
            manifest_path = gen_dir / MANIFEST_NAME
            if manifest_path.is_symlink():
                raise WorkspaceError(
                    "artifact.symlink_forbidden",
                    f"Generation '{generation_id}' manifest is a symlink.",
                    category="auth_security",
                )
            if not manifest_path.is_file():
                raise WorkspaceError(
                    "workspace.snapshot_expired",
                    f"Generation '{generation_id}' manifest not found.",
                    category="concurrency",
                )
            manifest = ArtifactManifest.from_file(manifest_path)
            if manifest.attempt_id != generation_id:
                raise WorkspaceError(
                    "artifact.corrupt_or_stale",
                    f"Manifest attempt_id '{manifest.attempt_id}' != generation '{generation_id}'.",
                    category="concurrency",
                )
        by_path = {f.relative_path: f for f in manifest.files}
        normalized = _normalize_artifact_relpath(relative_path)
        entry = by_path.get(normalized)
        if entry is None:
            raise WorkspaceError(
                "artifact.missing",
                f"Artifact '{relative_path}' is not part of generation '{generation_id}'.",
                category="domain_gate",
            )
        return self._verify_entry_file(gen_dir, generation_id, entry)

    def verify_integrity(
        self,
        generation_id: str,
        *,
        expected_head: GenerationHead | None = None,
    ) -> bool:
        try:
            if expected_head is not None:
                if generation_id != expected_head.active_generation_id:
                    return False
                gen_dir, manifest = verify_generation_head_and_manifest(
                    self._store.step_dir,
                    expected_head,
                    expected_step_id=self._store.step_id,
                )
            else:
                gen_dir = self._checked_generation_dir(generation_id)
                manifest_path = gen_dir / MANIFEST_NAME
                if manifest_path.is_symlink() or not manifest_path.is_file():
                    return False
                manifest = ArtifactManifest.from_file(manifest_path)
                if manifest.attempt_id != generation_id:
                    return False
            for item in manifest.files:
                self._verify_entry_file(gen_dir, generation_id, item)
        except (
            WorkspaceError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            OverflowError,
            RecursionError,
            json.JSONDecodeError,
        ):
            return False
        return True


@dataclass(frozen=True)
class ResumeDecision:
    eligible: bool
    reason: str
    active_generation_id: str | None = None


def evaluate_resume_eligibility(
    store: GenerationStore,
    *,
    active_generation_id: str | None = None,
    expected_manifest_sha256: str | None = None,
    expected_upstream_generations: Mapping[str, str] | None = None,
    required_relative_paths: Iterable[str] = (),
) -> ResumeDecision:
    """Unified resume eligibility check over verified Head and immutable generation manifests."""
    try:
        head = store.read_head()
    except WorkspaceError:
        return ResumeDecision(
            eligible=False,
            reason="head_corrupt",
            active_generation_id=active_generation_id,
        )
    if head is None:
        return ResumeDecision(eligible=False, reason="no_active_generation")
    if active_generation_id is not None and head.active_generation_id != active_generation_id:
        return ResumeDecision(
            eligible=False,
            reason="head_generation_mismatch",
            active_generation_id=active_generation_id,
        )
    if expected_manifest_sha256 is not None and head.manifest_sha256 != expected_manifest_sha256:
        return ResumeDecision(
            eligible=False,
            reason="head_manifest_digest_mismatch",
            active_generation_id=head.active_generation_id,
        )
    gen_id = head.active_generation_id
    resolver = ArtifactResolver(store)
    try:
        manifest = resolver.verify_head_manifest(head)
    except WorkspaceError as exc:
        reason = (
            "manifest_missing" if exc.code == "workspace.snapshot_expired" else "manifest_corrupt"
        )
        return ResumeDecision(eligible=False, reason=reason, active_generation_id=gen_id)
    if expected_upstream_generations:
        for step, expected_gen in expected_upstream_generations.items():
            if manifest.upstream_generation_ids.get(step) != expected_gen:
                return ResumeDecision(
                    eligible=False,
                    reason=f"upstream_generation_changed:{step}",
                    active_generation_id=gen_id,
                )
    present = {f.relative_path for f in manifest.files}
    for req in required_relative_paths:
        try:
            norm_req = _normalize_artifact_relpath(req)
        except WorkspaceError:
            return ResumeDecision(
                eligible=False,
                reason=f"invalid_required_artifact:{req}",
                active_generation_id=gen_id,
            )
        if norm_req not in present:
            return ResumeDecision(
                eligible=False,
                reason=f"missing_required_artifact:{req}",
                active_generation_id=gen_id,
            )
    if not resolver.verify_integrity(gen_id, expected_head=head):
        return ResumeDecision(
            eligible=False, reason="artifact_checksum_mismatch", active_generation_id=gen_id
        )
    return ResumeDecision(eligible=True, reason="verified", active_generation_id=gen_id)
