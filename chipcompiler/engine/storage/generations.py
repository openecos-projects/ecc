"""ADR-D2 Pure Immutable Generation Storage, Persistent Head CAS, NFS Probe, Cross-Process ReaderPin
& Reachability GC.

Storage layout per step directory:
  <step_dir>/
    .staging/<attempt_id>/
      tools/<pass>/<invocation_id>/tool-result.v1.json
      <artifacts...>
    .generations/
      head.json                         # Persistent CAS authoritative active Head (P0-N04)
      .pins/<gen_id>/<pin_id>.json      # Cross-process ReaderPin records (P0-N04)
      .uncertain/<gen_id>.json          # Cross-process COMMIT_UNCERTAIN markers (P0-N04)
      <attempt_id>/
        artifact-manifest.v1.json
        <artifacts...>
    .quarantine/<attempt_id>/
      repro/repro-manifest.v1.json
      crash_summary.json

Enforces (P0-N04):
- 5-step commit order: fsync all data files -> write+fsync artifact-manifest.v1.json ->
  fsync staging dir -> atomic rename to .generations/<attempt_id> -> atomic CAS update of
  `.generations/head.json` + fsync `.generations` dir.
- NFS mount capability probe: fail-closed when `/proc/mounts` is unreadable, no mount matches,
  or `nolock`/`local_lock=all`/`local_lock=flock` is active without an external distributed mutex.
- Persistent cross-process ReaderPin registration/retirement preventing concurrent pin vs GC race.
- 3-class reachability GC protecting:
    1) active generation (from persistent head.json & registry)
    2) all pinned retiring generations (from memory + `.pins/` directory)
    3) all COMMIT_UNCERTAIN generations (from memory + `.uncertain/` directory)
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.model import WorkspaceError

MANIFEST_NAME = "artifact-manifest.v1.json"
HEAD_NAME = "head.json"
PINS_DIR_NAME = ".pins"
UNCERTAIN_DIR_NAME = ".uncertain"
STORE_LOCK_NAME = ".store.lock"


_THREAD_FLOCK_DEPTH = threading.local()


@contextmanager
def _cross_process_store_lock(generations_root: Path | None) -> Iterator[None]:
    """Reentrant-safe cross-process POSIX flock around Head CAS, ReaderPin, and GC (P0-N04)."""
    if generations_root is None:
        yield
        return
    generations_root.mkdir(parents=True, exist_ok=True)
    lock_path = (generations_root / STORE_LOCK_NAME).resolve()
    depths: dict[Path, int] | None = getattr(_THREAD_FLOCK_DEPTH, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_FLOCK_DEPTH.depths = depths
    depth = depths.get(lock_path, 0)
    if depth > 0:
        depths[lock_path] = depth + 1
        try:
            yield
        finally:
            depths[lock_path] = depth
        return
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        depths[lock_path] = 1
        try:
            yield
        finally:
            depths.pop(lock_path, None)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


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
    """Inspect mount options for *path* and fail closed on unverified or nolock NFS (P0-N04)."""
    resolved = str(path.resolve())
    if proc_mounts_text is None:
        try:
            proc_mounts_text = Path("/proc/mounts").read_text(encoding="utf-8")
        except OSError as exc:
            if has_distributed_mutex:
                return NfsCapabilityReport(
                    is_nfs=False,
                    mount_point=None,
                    mount_options=(),
                    has_cross_host_flock=True,
                )
            return NfsCapabilityReport(
                is_nfs=False,
                mount_point=None,
                mount_options=(),
                has_cross_host_flock=False,
                reason=f"Unable to read /proc/mounts to prove filesystem lock safety: {exc}",
            )

    best_match: tuple[str, str, tuple[str, ...]] | None = None
    for line in proc_mounts_text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        _device, mount_point, fs_type, opts_raw = parts[0], parts[1], parts[2], parts[3]
        if (resolved == mount_point or resolved.startswith(mount_point.rstrip("/") + "/")) and (
            best_match is None or len(mount_point) > len(best_match[0])
        ):
            best_match = (mount_point, fs_type, tuple(opts_raw.split(",")))

    if best_match is None:
        if has_distributed_mutex:
            return NfsCapabilityReport(
                is_nfs=False,
                mount_point=None,
                mount_options=(),
                has_cross_host_flock=True,
            )
        return NfsCapabilityReport(
            is_nfs=False,
            mount_point=None,
            mount_options=(),
            has_cross_host_flock=False,
            reason=(
                f"No mount entry matched '{resolved}'; refusing unverified shared-storage writes."
            ),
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
    unsafe_local_lock = (
        "nolock" in opt_set or "local_lock=all" in opt_set or "local_lock=flock" in opt_set
    )
    if unsafe_local_lock and not has_distributed_mutex:
        return NfsCapabilityReport(
            is_nfs=True,
            mount_point=mount_point,
            mount_options=options,
            has_cross_host_flock=False,
            reason=(
                f"NFS mount '{mount_point}' uses unsupported lock mode "
                f"({','.join(sorted(opt_set & {'nolock', 'local_lock=all', 'local_lock=flock'}))}) "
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


def _write_json_durable(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        written = 0
        while written < len(raw):
            n = os.write(fd, raw[written:])
            if n <= 0:
                raise OSError("short write while persisting generation metadata")
            written += n
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _normalize_artifact_relpath(relative_path: str) -> str:
    """Normalize a relative artifact path while preserving dot-prefixed filenames (R8-05)."""
    raw = relative_path.replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.startswith("/"):
        raise WorkspaceError(
            "artifact.path_traversal",
            f"Artifact path must be relative and non-empty: {relative_path!r}",
            category="auth_security",
        )
    parts = [part for part in raw.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        raise WorkspaceError(
            "artifact.path_traversal",
            f"Artifact path escapes generation root: {relative_path!r}",
            category="auth_security",
        )
    return "/".join(parts)


def _ensure_no_symlink_components(
    root: Path,
    rel_posix: str,
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "auth_security",
) -> Path:
    """Reject symlinks on root or any intermediate/leaf component along rel_posix."""
    if root.is_symlink():
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Generation root is a symlink: {root}",
            category=category,
        )
    cur = root
    for part in rel_posix.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise error_cls(
                "artifact.symlink_forbidden",
                f"Symlink forbidden in artifact path: {rel_posix}",
                category=category,
            )
    return cur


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
class GenerationHead:
    schema_version: int
    step_id: str
    active_generation_id: str
    writer_generation: int
    manifest_sha256: str
    updated_at: float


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
    """Atomic mutex + persistent on-disk pin/uncertain mirror coordinating ReaderPin and GC
    (P0-N04).
    """

    def __init__(self, generations_root: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._generations_root = generations_root
        self._states: dict[str, str] = {}
        self._pins: dict[str, dict[str, ReaderPin]] = {}

    def bind_generations_root(self, generations_root: Path) -> None:
        with self._lock:
            self._generations_root = generations_root

    def _pins_dir(self, generation_id: str) -> Path | None:
        if self._generations_root is None:
            return None
        return self._generations_root / PINS_DIR_NAME / generation_id

    def _uncertain_path(self, generation_id: str) -> Path | None:
        if self._generations_root is None:
            return None
        return self._generations_root / UNCERTAIN_DIR_NAME / f"{generation_id}.json"

    def _has_disk_pins(self, generation_id: str) -> bool:
        pdir = self._pins_dir(generation_id)
        if pdir is None or not pdir.is_dir():
            return False
        return any(p.suffix == ".json" for p in pdir.iterdir() if p.is_file())

    def _disk_active_head(self) -> str | None:
        if self._generations_root is None:
            return None
        head_path = self._generations_root / HEAD_NAME
        if not head_path.is_file():
            return None
        try:
            data = json.loads(head_path.read_text(encoding="utf-8"))
            val = data.get("active_generation_id")
            return str(val) if isinstance(val, str) and val else None
        except (OSError, json.JSONDecodeError):
            return None

    def mark_active(self, generation_id: str) -> None:
        with self._lock:
            self._states[generation_id] = "active"
            self._pins.setdefault(generation_id, {})

    def mark_commit_uncertain(self, generation_id: str) -> None:
        with self._lock, _cross_process_store_lock(self._generations_root):
            self._states[generation_id] = "commit_uncertain"
            upath = self._uncertain_path(generation_id)
            if upath is not None:
                _write_json_durable(
                    upath, {"generation_id": generation_id, "marked_at": time.time()}
                )

    def clear_commit_uncertain(self, generation_id: str) -> None:
        with self._lock, _cross_process_store_lock(self._generations_root):
            if self._states.get(generation_id) == "commit_uncertain":
                self._states.pop(generation_id, None)
            upath = self._uncertain_path(generation_id)
            if upath is not None:
                upath.unlink(missing_ok=True)

    def acquire_pin(
        self,
        generation_id: str,
        *,
        reader_instance_id: str,
        host_id: str = "local",
        boot_id: str = "boot_0",
        process_start_id: str = "proc_0",
    ) -> ReaderPin:
        with self._lock, _cross_process_store_lock(self._generations_root):
            state = self._states.get(generation_id)
            disk_head = self._disk_active_head()
            is_active = state == "active" or (state is None and disk_head == generation_id)
            if not is_active:
                raise WorkspaceError(
                    "workspace.snapshot_expired",
                    f"Generation '{generation_id}' is not active "
                    f"(state={state!r}, head={disk_head!r}); rebind to active Head.",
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
            pdir = self._pins_dir(generation_id)
            if pdir is not None:
                _write_json_durable(
                    pdir / f"{pin.pin_id}.json",
                    {
                        "pin_id": pin.pin_id,
                        "generation_id": generation_id,
                        "reader_instance_id": reader_instance_id,
                        "host_id": host_id,
                        "boot_id": boot_id,
                        "process_start_id": process_start_id,
                        "pid": os.getpid(),
                    },
                )
            return pin

    def release_pin(self, pin: ReaderPin) -> None:
        with self._lock, _cross_process_store_lock(self._generations_root):
            gen_pins = self._pins.get(pin.generation_id)
            if gen_pins:
                gen_pins.pop(pin.pin_id, None)
            pdir = self._pins_dir(pin.generation_id)
            if pdir is not None:
                (pdir / f"{pin.pin_id}.json").unlink(missing_ok=True)

    def retire_generation(self, generation_id: str) -> None:
        """Atomically transition active -> retiring (forbids any new ReaderPin)."""
        with self._lock, _cross_process_store_lock(self._generations_root):
            if (
                self._states.get(generation_id) == "active"
                or self._disk_active_head() != generation_id
            ):
                self._states[generation_id] = "retiring"

    def active_pin_count(self, generation_id: str) -> int:
        with self._lock:
            mem_count = len(self._pins.get(generation_id, {}))
            pdir = self._pins_dir(generation_id)
            disk_count = (
                sum(1 for p in pdir.iterdir() if p.is_file() and p.suffix == ".json")
                if pdir is not None and pdir.is_dir()
                else 0
            )
            return max(mem_count, disk_count)

    def try_claim_for_deletion(self, generation_id: str) -> bool:
        """Atomically CAS retiring -> deleting ONLY when live memory + disk pin count == 0."""
        with self._lock:
            if self._disk_active_head() == generation_id:
                return False
            if self._states.get(generation_id) not in {"retiring", None}:
                return False
            if self._pins.get(generation_id) or self._has_disk_pins(generation_id):
                return False
            upath = self._uncertain_path(generation_id)
            if upath is not None and upath.is_file():
                return False
            self._states[generation_id] = "deleting"
            return True

    def protected_generations(self) -> set[str]:
        """Return the 3 protected generation classes across memory and disk state."""
        with self._lock:
            protected: set[str] = set()
            disk_head = self._disk_active_head()
            if disk_head is not None:
                protected.add(disk_head)
            for gen_id, state in self._states.items():
                if state in {"active", "commit_uncertain"} or (
                    state == "retiring" and (self._pins.get(gen_id) or self._has_disk_pins(gen_id))
                ):
                    protected.add(gen_id)
            if self._generations_root is not None:
                pins_root = self._generations_root / PINS_DIR_NAME
                if pins_root.is_dir():
                    for gdir in pins_root.iterdir():
                        if gdir.is_dir() and any(
                            p.suffix == ".json" for p in gdir.iterdir() if p.is_file()
                        ):
                            protected.add(gdir.name)
                uncertain_root = self._generations_root / UNCERTAIN_DIR_NAME
                if uncertain_root.is_dir():
                    for ufile in uncertain_root.iterdir():
                        if ufile.is_file() and ufile.suffix == ".json":
                            protected.add(ufile.stem)
            return protected

    def finalize_deleted(self, generation_id: str) -> None:
        with self._lock:
            self._states.pop(generation_id, None)
            self._pins.pop(generation_id, None)
            pdir = self._pins_dir(generation_id)
            if pdir is not None and pdir.is_dir():
                shutil.rmtree(pdir, ignore_errors=True)


@dataclass(frozen=True)
class CommitResult:
    generation_id: str
    generation_dir: Path
    manifest: ArtifactManifest
    head: GenerationHead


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
        """Read persistent authoritative Head from `.generations/head.json`.

        Returns ``None`` ONLY when ``.generations/head.json`` does not exist.
        When ``head.json`` exists but is unreadable, malformed JSON, a symlink, or
        missing a valid non-empty ``active_generation_id``, raises ``WorkspaceError``
        so callers fail closed instead of falling back to legacy output paths (P0-N04).
        """
        if not self.head_path.exists() and not self.head_path.is_symlink():
            return None
        if self.head_path.is_symlink() or not self.head_path.is_file():
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Generation head '{self.head_path}' is not a regular file.",
                category="concurrency",
            )
        try:
            data = json.loads(self.head_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Generation head '{self.head_path}' is corrupt or unreadable: {exc}",
                category="concurrency",
            ) from exc
        active_id = data.get("active_generation_id") if isinstance(data, dict) else None
        if not isinstance(active_id, str) or not active_id.strip():
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Generation head '{self.head_path}' is missing a valid active_generation_id.",
                category="concurrency",
            )
        raw_step_id = data.get("step_id") if isinstance(data, dict) else None
        if not isinstance(raw_step_id, str) or not raw_step_id.strip():
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Generation head '{self.head_path}' is missing a valid step_id.",
                category="concurrency",
            )
        raw_manifest_sha = data.get("manifest_sha256") if isinstance(data, dict) else None
        if not isinstance(raw_manifest_sha, str) or not raw_manifest_sha.strip():
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Generation head '{self.head_path}' is missing a valid manifest_sha256.",
                category="concurrency",
            )
        try:
            return GenerationHead(
                schema_version=int(data.get("schema_version", 1)),
                step_id=raw_step_id.strip(),
                active_generation_id=active_id.strip(),
                writer_generation=int(data.get("writer_generation", 1)),
                manifest_sha256=raw_manifest_sha.strip(),
                updated_at=float(data.get("updated_at", 0.0)),
            )
        except (TypeError, ValueError) as exc:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Generation head '{self.head_path}' has invalid field types: {exc}",
                category="concurrency",
            ) from exc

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
        if self.staging_root.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Staging root is a symlink: {self.staging_root}",
                category="contract",
            )
        staging_dir = self.staging_root / attempt_id
        if staging_dir.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Staging directory is a symlink: {staging_dir}",
                category="contract",
            )
        staging_dir.mkdir(parents=True, exist_ok=True)
        return staging_dir

    def tool_result_path(self, attempt_id: str, pass_id: str, invocation_id: str) -> Path:
        path = (
            self.staging_root
            / attempt_id
            / "tools"
            / pass_id
            / invocation_id
            / "tool-result.v1.json"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def commit_generation(
        self,
        attempt_id: str,
        *,
        writer_generation: int | None = None,
        upstream_generation_ids: Mapping[str, str] | None = None,
        previous_active_generation_id: str | None = None,
        proc_mounts_text: str | None = None,
        has_distributed_mutex: bool = False,
    ) -> CommitResult:
        """Execute ADR-D2 5-step durable commit with cross-process flock Head CAS (P0-N04)."""
        self.ensure_write_safe(
            proc_mounts_text=proc_mounts_text,
            has_distributed_mutex=has_distributed_mutex,
        )
        with _cross_process_store_lock(self.generations_root):
            return self._commit_generation_locked(
                attempt_id,
                writer_generation=writer_generation,
                upstream_generation_ids=upstream_generation_ids,
                previous_active_generation_id=previous_active_generation_id,
            )

    def _commit_generation_locked(
        self,
        attempt_id: str,
        *,
        writer_generation: int | None = None,
        upstream_generation_ids: Mapping[str, str] | None = None,
        previous_active_generation_id: str | None = None,
    ) -> CommitResult:
        current_head = self.read_head()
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

        if self.staging_root.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Staging root is a symlink: {self.staging_root}",
                category="contract",
            )
        staging_dir = self.staging_root / attempt_id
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
        staging_root_real = self.staging_root.resolve()
        staging_real = staging_dir.resolve()
        if staging_real.parent != staging_root_real:
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Staging directory escapes staging root: {staging_dir}",
                category="contract",
            )
        if self.generations_root.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Generations root is a symlink: {self.generations_root}",
                category="contract",
            )

        # Pass 1 (READ-ONLY full-tree validation — R8-01): Validate ALL directories and files
        # (including root and nested artifact-manifest.v1.json) BEFORE unlinking or mutating!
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

        # Pass 2: Only AFTER complete read-only validation succeeds, remove any single-link
        # pre-existing root manifest, fsync/hash files, and create manifest exclusively.
        if preexisting_root_manifest is not None:
            preexisting_root_manifest.unlink()

        entries: list[ArtifactEntry] = []
        for file_path, rel, st in validated_files:
            _fsync_file(file_path)
            entries.append(
                ArtifactEntry(
                    relative_path=rel,
                    sha256=_sha256_file(file_path),
                    size_bytes=st.st_size,
                    dev=st.st_dev,
                    ino=st.st_ino,
                )
            )

        # Step 2: Write and fsync artifact-manifest.v1.json inside staging via O_CREAT|O_EXCL.
        manifest = ArtifactManifest(
            schema_version=1,
            step_id=self.step_id,
            attempt_id=attempt_id,
            writer_generation=next_writer_gen,
            upstream_generation_ids=dict(upstream_generation_ids or {}),
            files=tuple(entries),
        )
        manifest_path = staging_dir / MANIFEST_NAME
        manifest_bytes = (json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        if manifest_path.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Manifest target is a symlink: {manifest_path}",
                category="contract",
            )
        if manifest_path.exists():
            raise GenerationCommitError(
                "artifact.manifest_exists",
                f"Unexpected pre-existing manifest after validation: {manifest_path}",
                category="contract",
            )
        mfd = os.open(
            manifest_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o644,
        )
        try:
            with os.fdopen(mfd, "wb") as mfh:
                mfh.write(manifest_bytes)
                mfh.flush()
                os.fsync(mfh.fileno())
        except Exception:
            with suppress(OSError):
                manifest_path.unlink()
            raise

        # Step 3: fsync staging directory itself.
        _fsync_dir(staging_dir)

        # Step 4: Atomic same-filesystem rename to .generations/<attempt_id> + fsync .generations.
        self.generations_root.mkdir(parents=True, exist_ok=True)
        target_dir = self.generations_root / attempt_id
        if target_dir.exists() or target_dir.is_symlink():
            raise GenerationCommitError(
                "artifact.generation_exists",
                f"Generation '{attempt_id}' already exists; generations are immutable.",
                category="concurrency",
            )
        os.rename(staging_dir, target_dir)
        _fsync_dir(self.generations_root)

        final_manifest = ArtifactManifest.from_file(target_dir / MANIFEST_NAME)

        # Step 5: Persist authoritative Head atomically to `.generations/head.json` & retire prior
        # Head.
        head = GenerationHead(
            schema_version=1,
            step_id=self.step_id,
            active_generation_id=attempt_id,
            writer_generation=next_writer_gen,
            manifest_sha256=final_manifest.manifest_sha256,
            updated_at=time.time(),
        )
        _write_json_durable(
            self.head_path,
            {
                "schema_version": head.schema_version,
                "step_id": head.step_id,
                "active_generation_id": head.active_generation_id,
                "writer_generation": head.writer_generation,
                "manifest_sha256": head.manifest_sha256,
                "updated_at": head.updated_at,
            },
        )
        self.pin_registry.mark_active(attempt_id)
        prior_id = previous_active_generation_id or (
            current_head.active_generation_id if current_head is not None else None
        )
        if prior_id and prior_id != attempt_id:
            self.pin_registry.retire_generation(prior_id)

        return CommitResult(
            generation_id=attempt_id,
            generation_dir=target_dir,
            manifest=final_manifest,
            head=head,
        )

    def quarantine_staging(self, attempt_id: str) -> Path:
        """Isolate failed attempt's bounded diagnostics/repro metadata without polluting active
        Head.
        """
        q_dir = self.quarantine_root / attempt_id
        q_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = self.staging_root / attempt_id
        if staging_dir.is_dir():
            tools_src = staging_dir / "tools"
            if tools_src.is_dir():
                tools_dst = q_dir / "tools"
                if tools_dst.exists():
                    shutil.rmtree(tools_dst)
                shutil.copytree(tools_src, tools_dst)
            shutil.rmtree(staging_dir, ignore_errors=True)
        return q_dir

    def collect_garbage(self) -> tuple[list[str], list[str]]:
        """3-class reachability GC across memory & persistent disk pin/head/uncertain state under
        cross-process lock.
        """
        if not self.generations_root.is_dir():
            return [], []

        with _cross_process_store_lock(self.generations_root):
            protected = self.pin_registry.protected_generations()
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
                if not entry.is_dir() or entry.name.startswith("."):
                    continue
                gen_id = entry.name
                if gen_id in protected:
                    retained.append(gen_id)
                    continue
                if not self.pin_registry.try_claim_for_deletion(gen_id):
                    retained.append(gen_id)
                    continue
                shutil.rmtree(entry, ignore_errors=False)
                self.pin_registry.finalize_deleted(gen_id)
                deleted.append(gen_id)

            return deleted, retained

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
    """Hold ONE cross-process ReaderPin on a single verified Generation across multiple artifact
    reads (R6-06).

    Prevents Head updates mid-signoff from mixing artifacts across two generations, and verifies
    the Generation manifest against Head (attempt_id, step_id, manifest_sha256) up front.
    """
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
        # Verify manifest identity & digest immediately against pinned Head before any artifact
        # lookup!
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
    """Resolve a step artifact through active Generation Head (fail-closed when Head exists —
    P0-N04).

    Prefer ``pin_step_artifact()`` whenever the caller reads the returned path so the cross-process
    ReaderPin stays held across the entire read/copy operation.
    """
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
        if self._store.generations_root.is_symlink():
            raise WorkspaceError(
                "artifact.symlink_forbidden",
                f"Generations root is a symlink: {self._store.generations_root}",
                category="auth_security",
            )
        raw_gen_dir = self._store.generations_root / generation_id
        if raw_gen_dir.is_symlink():
            raise WorkspaceError(
                "artifact.symlink_forbidden",
                f"Generation directory is a symlink: {generation_id}",
                category="auth_security",
            )
        gen_dir = raw_gen_dir.resolve()
        if not gen_dir.is_relative_to(self._store.generations_root.resolve()):
            raise WorkspaceError(
                "artifact.path_traversal",
                f"Generation path escapes generations root: {generation_id}",
                category="auth_security",
            )
        return gen_dir

    def verify_head_manifest(self, head: GenerationHead) -> ArtifactManifest:
        """Load and strictly verify that a Generation manifest matches its pinned Head (R6-06)."""
        gen_dir = self._checked_generation_dir(head.active_generation_id)
        manifest_path = gen_dir / MANIFEST_NAME
        if manifest_path.is_symlink():
            raise WorkspaceError(
                "artifact.symlink_forbidden",
                f"Generation '{head.active_generation_id}' manifest is a symlink.",
                category="auth_security",
            )
        if not manifest_path.is_file():
            raise WorkspaceError(
                "workspace.snapshot_expired",
                f"Generation '{head.active_generation_id}' manifest not found.",
                category="concurrency",
            )
        try:
            manifest = ArtifactManifest.from_file(manifest_path)
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Generation '{head.active_generation_id}' manifest is corrupt: {exc}",
                category="concurrency",
            ) from exc
        if manifest.attempt_id != head.active_generation_id:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                (
                    f"Manifest attempt_id '{manifest.attempt_id}' "
                    f"!= head '{head.active_generation_id}'."
                ),
                category="concurrency",
            )
        if not head.step_id or manifest.step_id != head.step_id:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Manifest step_id '{manifest.step_id}' != head '{head.step_id}'.",
                category="concurrency",
            )
        if self._store.step_id != "step" and head.step_id != self._store.step_id:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Head step_id '{head.step_id}' != expected step '{self._store.step_id}'.",
                category="concurrency",
            )
        if not head.manifest_sha256 or manifest.manifest_sha256 != head.manifest_sha256:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Manifest digest mismatch for generation '{head.active_generation_id}'.",
                category="concurrency",
            )
        return manifest

    def _verify_entry_file(self, gen_dir: Path, generation_id: str, entry: ArtifactEntry) -> Path:
        normalized = _normalize_artifact_relpath(entry.relative_path)
        raw_target = _ensure_no_symlink_components(gen_dir, normalized)
        target = raw_target.resolve()
        if not target.is_relative_to(gen_dir):
            raise WorkspaceError(
                "artifact.path_traversal",
                f"Artifact path escapes generation root: {entry.relative_path}",
                category="auth_security",
            )
        if not target.is_file():
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Artifact '{entry.relative_path}' is missing on disk in '{generation_id}'.",
                category="concurrency",
            )
        try:
            st = raw_target.lstat()
            actual_sha = _sha256_file(target)
        except OSError as exc:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Artifact '{entry.relative_path}' could not be read: {exc}",
                category="concurrency",
            ) from exc
        if st.st_size != entry.size_bytes or actual_sha != entry.sha256:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Artifact '{entry.relative_path}' checksum mismatch in '{generation_id}'.",
                category="concurrency",
            )
        return target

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
            manifest = self.verify_head_manifest(expected_head)
            gen_dir = self._checked_generation_dir(expected_head.active_generation_id)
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
                manifest = self.verify_head_manifest(expected_head)
                gen_dir = self._checked_generation_dir(expected_head.active_generation_id)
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
        except (WorkspaceError, OSError, ValueError, KeyError, json.JSONDecodeError):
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
    gen_id = head.active_generation_id
    resolver = ArtifactResolver(store)
    try:
        manifest = resolver.verify_head_manifest(head)
    except WorkspaceError as exc:
        reason = "manifest_missing" if exc.code == "workspace.snapshot_expired" else "head_corrupt"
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
