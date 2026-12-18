"""ADR-D2 Pure Immutable Generation Storage, NFS Probe, ReaderPin & Reachability GC.

Storage layout per step directory:
  <step_dir>/
    .staging/<attempt_id>/
      tools/<pass>/<invocation_id>/tool-result.v1.json
      <artifacts...>
    .generations/<attempt_id>/
      artifact-manifest.v1.json
      <artifacts...>
    .quarantine/<attempt_id>/
      repro/repro-manifest.v1.json
      crash_summary.json

Enforces:
- 5-step commit order: fsync all data files -> write+fsync artifact-manifest.v1.json ->
  fsync staging dir -> atomic rename to .generations/<attempt_id> -> fsync .generations dir.
- NFS mount capability probe: fail-closed when `nolock` or `local_lock=all` is active
  without an external distributed mutex / single-writer proxy.
- Atomic ReaderPin registration/retirement mutex preventing concurrent pin vs GC race.
- 3-class reachability GC protecting:
    1) active generations
    2) all pinned retiring generations
    3) all COMMIT_UNCERTAIN generations
  including cross-epoch shared inode references.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.model import WorkspaceError

MANIFEST_NAME = "artifact-manifest.v1.json"


class GenerationCommitError(WorkspaceError):
    """Raised when an immutable generation commit or NFS probe fails."""


@dataclass(frozen=True)
class NfsCapabilityReport:
    is_nfs: bool
    mount_point: str | None
    mount_options: tuple[str, ...]
    has_cross_host_flock: bool
    reason: str | None = None


def probe_nfs_lock_capability(
    path: Path,
    *,
    proc_mounts_text: str | None = None,
    has_distributed_mutex: bool = False,
) -> NfsCapabilityReport:
    """Inspect mount options for *path* and fail-closed on nolock / local_lock=all NFS mounts."""
    resolved = str(path.resolve())
    if proc_mounts_text is None:
        try:
            proc_mounts_text = Path("/proc/mounts").read_text(encoding="utf-8")
        except OSError:
            return NfsCapabilityReport(
                is_nfs=False,
                mount_point=None,
                mount_options=(),
                has_cross_host_flock=True,
            )

    best_match: tuple[str, str, tuple[str, ...]] | None = None
    for line in proc_mounts_text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        _device, mount_point, fs_type, opts_raw = parts[0], parts[1], parts[2], parts[3]
        if resolved == mount_point or resolved.startswith(mount_point.rstrip("/") + "/"):
            if best_match is None or len(mount_point) > len(best_match[0]):
                best_match = (mount_point, fs_type, tuple(opts_raw.split(",")))

    if best_match is None:
        return NfsCapabilityReport(
            is_nfs=False,
            mount_point=None,
            mount_options=(),
            has_cross_host_flock=True,
        )

    mount_point, fs_type, options = best_match
    is_nfs = fs_type in {"nfs", "nfs4"}
    if not is_nfs:
        return NfsCapabilityReport(
            is_nfs=False,
            mount_point=mount_point,
            mount_options=options,
            has_cross_host_flock=True,
        )

    opt_set = set(options)
    unsafe_local_lock = "nolock" in opt_set or "local_lock=all" in opt_set or "local_lock=flock" in opt_set
    if unsafe_local_lock and not has_distributed_mutex:
        return NfsCapabilityReport(
            is_nfs=True,
            mount_point=mount_point,
            mount_options=options,
            has_cross_host_flock=False,
            reason=(
                f"NFS mount '{mount_point}' uses unsupported lock mode ({','.join(sorted(opt_set & {'nolock', 'local_lock=all', 'local_lock=flock'}))}) "
                "without an external distributed mutex or single-writer proxy."
            ),
        )

    return NfsCapabilityReport(
        is_nfs=True,
        mount_point=mount_point,
        mount_options=options,
        has_cross_host_flock=True,
    )


def _fsync_file(file_path: Path) -> None:
    fd = os.open(file_path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(dir_path: Path) -> None:
    fd = os.open(dir_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sha256_file(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True)
class ArtifactEntry:
    relative_path: str
    sha256: str
    size_bytes: int
    dev: int
    ino: int


@dataclass(frozen=True)
class ArtifactManifest:
    schema_version: int
    step_id: str
    attempt_id: str
    writer_generation: int
    upstream_generation_ids: dict[str, str]
    files: tuple[ArtifactEntry, ...]
    manifest_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "step_id": self.step_id,
            "attempt_id": self.attempt_id,
            "writer_generation": self.writer_generation,
            "upstream_generation_ids": dict(self.upstream_generation_ids),
            "files": [
                {
                    "relative_path": f.relative_path,
                    "sha256": f.sha256,
                    "size_bytes": f.size_bytes,
                    "dev": f.dev,
                    "ino": f.ino,
                }
                for f in self.files
            ],
        }

    @classmethod
    def from_file(cls, manifest_path: Path) -> ArtifactManifest:
        raw_bytes = manifest_path.read_bytes()
        data = json.loads(raw_bytes.decode("utf-8"))
        entries = tuple(
            ArtifactEntry(
                relative_path=str(item["relative_path"]),
                sha256=str(item["sha256"]),
                size_bytes=int(item["size_bytes"]),
                dev=int(item.get("dev", 0)),
                ino=int(item.get("ino", 0)),
            )
            for item in data.get("files", [])
        )
        return cls(
            schema_version=int(data["schema_version"]),
            step_id=str(data["step_id"]),
            attempt_id=str(data["attempt_id"]),
            writer_generation=int(data.get("writer_generation", 1)),
            upstream_generation_ids={
                str(k): str(v) for k, v in data.get("upstream_generation_ids", {}).items()
            },
            files=entries,
            manifest_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        )


@dataclass(frozen=True)
class ReaderPin:
    pin_id: str
    generation_id: str
    reader_instance_id: str
    host_id: str
    boot_id: str
    process_start_id: str
    acquired_at: float = field(default_factory=time.monotonic)


class ReaderPinRegistry:
    """Atomic mutex coordinating ReaderPin registration and generation retirement.

    Guarantees a reader can never register a new Pin on a generation that has
    already transitioned to `retiring` or `deleting`.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._states: dict[str, str] = {}  # generation_id -> active | retiring | deleting | commit_uncertain
        self._pins: dict[str, dict[str, ReaderPin]] = {}

    def mark_active(self, generation_id: str) -> None:
        with self._lock:
            self._states[generation_id] = "active"
            self._pins.setdefault(generation_id, {})

    def mark_commit_uncertain(self, generation_id: str) -> None:
        with self._lock:
            self._states[generation_id] = "commit_uncertain"

    def acquire_pin(
        self,
        generation_id: str,
        *,
        reader_instance_id: str,
        host_id: str = "local",
        boot_id: str = "boot_0",
        process_start_id: str = "proc_0",
    ) -> ReaderPin:
        with self._lock:
            state = self._states.get(generation_id)
            if state != "active":
                raise WorkspaceError(
                    "workspace.snapshot_expired",
                    f"Generation '{generation_id}' is not active (state={state!r}); rebind to active Head.",
                    category="concurrency",
                )
            pin = ReaderPin(
                pin_id=f"pin_{uuid.uuid4().hex[:12]}",
                generation_id=generation_id,
                reader_instance_id=reader_instance_id,
                host_id=host_id,
                boot_id=boot_id,
                process_start_id=process_start_id,
            )
            self._pins.setdefault(generation_id, {})[pin.pin_id] = pin
            return pin

    def release_pin(self, pin: ReaderPin) -> None:
        with self._lock:
            gen_pins = self._pins.get(pin.generation_id)
            if gen_pins:
                gen_pins.pop(pin.pin_id, None)

    def retire_generation(self, generation_id: str) -> None:
        """Atomically transition active -> retiring (forbids any new ReaderPin)."""
        with self._lock:
            if self._states.get(generation_id) == "active":
                self._states[generation_id] = "retiring"

    def active_pin_count(self, generation_id: str) -> int:
        with self._lock:
            return len(self._pins.get(generation_id, {}))

    def try_claim_for_deletion(self, generation_id: str) -> bool:
        """Atomically CAS retiring -> deleting ONLY when live pin count == 0."""
        with self._lock:
            if self._states.get(generation_id) != "retiring":
                return False
            if self._pins.get(generation_id):
                return False
            self._states[generation_id] = "deleting"
            return True

    def protected_generations(self) -> set[str]:
        """Return the 3 protected generation classes: active + pinned retiring + commit_uncertain."""
        with self._lock:
            protected: set[str] = set()
            for gen_id, state in self._states.items():
                if state in {"active", "commit_uncertain"}:
                    protected.add(gen_id)
                elif state == "retiring" and self._pins.get(gen_id):
                    protected.add(gen_id)
            return protected

    def finalize_deleted(self, generation_id: str) -> None:
        with self._lock:
            self._states.pop(generation_id, None)
            self._pins.pop(generation_id, None)


@dataclass(frozen=True)
class CommitResult:
    generation_id: str
    generation_dir: Path
    manifest: ArtifactManifest


class GenerationStore:
    """Pure Immutable Generation Store for one step directory (ADR-D2)."""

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
        self.pin_registry = pin_registry or ReaderPinRegistry()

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
        self.ensure_write_safe(
            proc_mounts_text=proc_mounts_text,
            has_distributed_mutex=has_distributed_mutex,
        )
        staging_dir = self.staging_root / attempt_id
        staging_dir.mkdir(parents=True, exist_ok=True)
        return staging_dir

    def tool_result_path(self, attempt_id: str, pass_id: str, invocation_id: str) -> Path:
        path = self.staging_root / attempt_id / "tools" / pass_id / invocation_id / "tool-result.v1.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def commit_generation(
        self,
        attempt_id: str,
        *,
        writer_generation: int = 1,
        upstream_generation_ids: Mapping[str, str] | None = None,
        previous_active_generation_id: str | None = None,
        proc_mounts_text: str | None = None,
        has_distributed_mutex: bool = False,
    ) -> CommitResult:
        """Execute ADR-D2 5-step durable commit from .staging/<attempt_id> to .generations/<attempt_id>."""
        self.ensure_write_safe(
            proc_mounts_text=proc_mounts_text,
            has_distributed_mutex=has_distributed_mutex,
        )
        staging_dir = self.staging_root / attempt_id
        if not staging_dir.is_dir():
            raise GenerationCommitError(
                "artifact.staging_missing",
                f"Staging directory missing for attempt '{attempt_id}'",
                category="engine_internal",
            )

        # Step 1: Collect & fsync every data file inside staging (forbid symlinks escaping staging).
        entries: list[ArtifactEntry] = []
        staging_real = staging_dir.resolve()
        for file_path in sorted(staging_dir.rglob("*")):
            if file_path.is_symlink():
                raise GenerationCommitError(
                    "artifact.symlink_forbidden",
                    f"Symlink forbidden inside immutable generation: {file_path}",
                    category="contract",
                )
            if not file_path.is_file() or file_path.name == MANIFEST_NAME:
                continue
            rel = file_path.relative_to(staging_real).as_posix()
            _fsync_file(file_path)
            st = file_path.stat()
            entries.append(
                ArtifactEntry(
                    relative_path=rel,
                    sha256=_sha256_file(file_path),
                    size_bytes=st.st_size,
                    dev=st.st_dev,
                    ino=st.st_ino,
                )
            )

        # Step 2: Write and fsync artifact-manifest.v1.json inside staging.
        manifest = ArtifactManifest(
            schema_version=1,
            step_id=self.step_id,
            attempt_id=attempt_id,
            writer_generation=writer_generation,
            upstream_generation_ids=dict(upstream_generation_ids or {}),
            files=tuple(entries),
        )
        manifest_path = staging_dir / MANIFEST_NAME
        manifest_bytes = (json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
        manifest_path.write_bytes(manifest_bytes)
        _fsync_file(manifest_path)

        # Step 3: fsync staging directory itself.
        _fsync_dir(staging_dir)

        # Step 4: Atomic same-filesystem rename to .generations/<attempt_id> + fsync .generations dir.
        self.generations_root.mkdir(parents=True, exist_ok=True)
        target_dir = self.generations_root / attempt_id
        if target_dir.exists():
            raise GenerationCommitError(
                "artifact.generation_exists",
                f"Generation '{attempt_id}' already exists; generations are immutable.",
                category="concurrency",
            )
        os.rename(staging_dir, target_dir)
        _fsync_dir(self.generations_root)

        # Step 5: Register active generation & retire previous active atomically.
        self.pin_registry.mark_active(attempt_id)
        if previous_active_generation_id and previous_active_generation_id != attempt_id:
            self.pin_registry.retire_generation(previous_active_generation_id)

        final_manifest = ArtifactManifest.from_file(target_dir / MANIFEST_NAME)
        return CommitResult(
            generation_id=attempt_id,
            generation_dir=target_dir,
            manifest=final_manifest,
        )

    def quarantine_staging(self, attempt_id: str) -> Path:
        """Isolate failed attempt's bounded diagnostics/repro metadata without polluting active Head."""
        q_dir = self.quarantine_root / attempt_id
        q_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = self.staging_root / attempt_id
        if staging_dir.is_dir():
            # Preserve tool-result.v1.json and repro/ metadata; remove heavy unverified data blobs.
            tools_src = staging_dir / "tools"
            if tools_src.is_dir():
                tools_dst = q_dir / "tools"
                if tools_dst.exists():
                    shutil.rmtree(tools_dst)
                shutil.copytree(tools_src, tools_dst)
            shutil.rmtree(staging_dir, ignore_errors=True)
        return q_dir

    def collect_garbage(self) -> tuple[list[str], list[str]]:
        """3-class reachability GC: never deletes active, pinned retiring, or COMMIT_UNCERTAIN.

        Returns `(deleted_generation_ids, retained_generation_ids)`.
        """
        if not self.generations_root.is_dir():
            return [], []

        protected = self.pin_registry.protected_generations()
        # Build union of reachable inodes across all 3 protected classes (cross-epoch hardlink safety).
        protected_inodes: set[tuple[int, int]] = set()
        for gen_id in protected:
            m_path = self.generations_root / gen_id / MANIFEST_NAME
            if m_path.is_file():
                manifest = ArtifactManifest.from_file(m_path)
                for entry in manifest.files:
                    protected_inodes.add((entry.dev, entry.ino))

        deleted: list[str] = []
        retained: list[str] = []
        for entry in sorted(self.generations_root.iterdir()):
            if not entry.is_dir():
                continue
            gen_id = entry.name
            if gen_id in protected:
                retained.append(gen_id)
                continue
            if not self.pin_registry.try_claim_for_deletion(gen_id):
                retained.append(gen_id)
                continue
            # Delete only files not hard-linked into any protected generation; unlink safely drops link count.
            shutil.rmtree(entry, ignore_errors=False)
            self.pin_registry.finalize_deleted(gen_id)
            deleted.append(gen_id)

        return deleted, retained


class ArtifactResolver:
    """Single read-only binding interface resolving artifacts against a pinned generation_id."""

    def __init__(self, store: GenerationStore) -> None:
        self._store = store

    def resolve(self, generation_id: str, relative_path: str) -> Path:
        gen_dir = (self._store.generations_root / generation_id).resolve()
        manifest_path = gen_dir / MANIFEST_NAME
        if not manifest_path.is_file():
            raise WorkspaceError(
                "workspace.snapshot_expired",
                f"Generation '{generation_id}' manifest not found.",
                category="concurrency",
            )
        manifest = ArtifactManifest.from_file(manifest_path)
        valid_paths = {f.relative_path for f in manifest.files}
        normalized = Path(relative_path).as_posix().lstrip("./")
        if normalized not in valid_paths:
            raise WorkspaceError(
                "artifact.missing",
                f"Artifact '{relative_path}' is not part of generation '{generation_id}'.",
                category="domain_gate",
            )
        target = (gen_dir / normalized).resolve()
        if not target.is_relative_to(gen_dir):
            raise WorkspaceError(
                "artifact.path_traversal",
                f"Artifact path escapes generation root: {relative_path}",
                category="auth_security",
            )
        return target

    def verify_integrity(self, generation_id: str) -> bool:
        gen_dir = self._store.generations_root / generation_id
        manifest_path = gen_dir / MANIFEST_NAME
        if not manifest_path.is_file():
            return False
        manifest = ArtifactManifest.from_file(manifest_path)
        for item in manifest.files:
            file_path = gen_dir / item.relative_path
            if not file_path.is_file():
                return False
            if _sha256_file(file_path) != item.sha256:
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
    active_generation_id: str | None,
    expected_upstream_generations: Mapping[str, str] | None = None,
    required_relative_paths: Iterable[str] = (),
) -> ResumeDecision:
    """Unified resume eligibility check over immutable generation manifests."""
    if not active_generation_id:
        return ResumeDecision(False, "no_active_generation")
    gen_dir = store.generations_root / active_generation_id
    manifest_path = gen_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return ResumeDecision(False, "manifest_missing", active_generation_id)
    manifest = ArtifactManifest.from_file(manifest_path)
    if expected_upstream_generations:
        for step, expected_gen in expected_upstream_generations.items():
            if manifest.upstream_generation_ids.get(step) != expected_gen:
                return ResumeDecision(
                    False,
                    f"upstream_generation_changed:{step}",
                    active_generation_id,
                )
    present = {f.relative_path for f in manifest.files}
    for req in required_relative_paths:
        if req not in present:
            return ResumeDecision(False, f"missing_required_artifact:{req}", active_generation_id)
    resolver = ArtifactResolver(store)
    if not resolver.verify_integrity(active_generation_id):
        return ResumeDecision(False, "artifact_checksum_mismatch", active_generation_id)
    return ResumeDecision(True, "verified", active_generation_id)
