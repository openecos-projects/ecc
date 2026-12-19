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

import hashlib
import json
import os
import shutil
import stat
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.data.step.generation_verify import (
    HEAD_NAME,
    MANIFEST_NAME,
    ArtifactEntry,
    ArtifactManifest,
    GenerationHead,
    checked_generation_dir,
    ensure_no_symlink_components,
    ensure_subdir_nofollow,
    generation_store_lock,
    normalize_artifact_relpath,
    read_generation_head,
    sha256_file,
    validate_single_component,
    verify_artifact_entry_file,
    verify_generation_head_and_manifest,
)
from chipcompiler.diagnostics.model import WorkspaceError

PINS_DIR_NAME = ".pins"
UNCERTAIN_DIR_NAME = ".uncertain"


class GenerationCommitError(WorkspaceError):
    """Raised when an immutable generation commit or NFS probe fails."""


@contextmanager
def _cross_process_store_lock(
    generations_root: Path | None,
    *,
    create: bool = True,
) -> Iterator[int | None]:
    """Reentrant-safe cross-process POSIX flock around Head CAS, ReaderPin, and GC (P0-N04)."""
    with generation_store_lock(
        generations_root,
        create=create,
        error_cls=GenerationCommitError,
    ) as gen_fd:
        yield gen_fd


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
    return normalize_artifact_relpath(relative_path)


def _ensure_no_symlink_components(
    root: Path,
    rel_posix: str,
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "auth_security",
) -> Path:
    """Reject symlinks on root or any intermediate/leaf component along rel_posix."""
    return ensure_no_symlink_components(
        root,
        rel_posix,
        error_cls=error_cls,
        category=category,
    )


def _sha256_file(file_path: Path) -> str:
    return sha256_file(file_path)


def _validate_generation_id(
    value: object,
    *,
    label: str = "attempt_id",
    error_cls: type[WorkspaceError] = GenerationCommitError,
    category: str = "contract",
) -> str:
    return validate_single_component(
        value,
        label=label,
        forbid_dot_prefix=True,
        forbidden_names=(HEAD_NAME,),
        max_length=128,
        error_cls=error_cls,
        category=category,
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

    def _get_generations_root(self) -> Path | None:
        with self._lock:
            return self._generations_root

    def _pins_dir(self, generation_id: str) -> Path | None:
        if self._generations_root is None:
            return None
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        return self._generations_root / PINS_DIR_NAME / safe_id

    def _uncertain_path(self, generation_id: str) -> Path | None:
        if self._generations_root is None:
            return None
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        return self._generations_root / UNCERTAIN_DIR_NAME / f"{safe_id}.json"

    def _has_disk_pins(self, generation_id: str) -> bool:
        pdir = self._pins_dir(generation_id)
        if pdir is None or pdir.is_symlink() or not pdir.is_dir():
            return False
        return any(
            p.suffix == ".json" for p in pdir.iterdir() if p.is_file() and not p.is_symlink()
        )

    def _existing_disk_generations(self) -> list[str]:
        if (
            self._generations_root is None
            or self._generations_root.is_symlink()
            or not self._generations_root.is_dir()
        ):
            return []
        return [
            entry.name
            for entry in sorted(self._generations_root.iterdir())
            if entry.is_dir() and not entry.is_symlink() and not entry.name.startswith(".")
        ]

    def _disk_active_head_status(self) -> tuple[str, str | None]:
        """Inspect persistent Head reachability: returns ``('absent'|'valid'|'corrupt', gen_id)``.

        Fails closed (``'corrupt'``) on unreadable, malformed, symlinked, or manifest-inconsistent
        Heads so GC never deletes recoverable generations (F02).
        """
        if self._generations_root is None:
            return ("absent", None)
        if self._generations_root.is_symlink():
            return ("corrupt", None)
        try:
            head = read_generation_head(self._generations_root.parent)
        except WorkspaceError:
            return ("corrupt", None)
        if head is None:
            return ("absent", None)
        try:
            verify_generation_head_and_manifest(self._generations_root.parent, head)
        except WorkspaceError:
            return ("corrupt", None)
        return ("valid", head.active_generation_id)

    def _disk_active_head(self) -> str | None:
        status, active_id = self._disk_active_head_status()
        return active_id if status == "valid" else None

    def mark_active(self, generation_id: str) -> None:
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        with self._lock:
            self._states[safe_id] = "active"
            self._pins.setdefault(safe_id, {})

    def mark_commit_uncertain(self, generation_id: str) -> None:
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=True), self._lock:
            self._states[safe_id] = "commit_uncertain"
            upath = self._uncertain_path(safe_id)
            if upath is not None:
                _write_json_durable(upath, {"generation_id": safe_id, "marked_at": time.time()})

    def clear_commit_uncertain(self, generation_id: str) -> None:
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=False), self._lock:
            if self._states.get(safe_id) == "commit_uncertain":
                self._states.pop(safe_id, None)
            upath = self._uncertain_path(safe_id)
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
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=True), self._lock:
            state = self._states.get(safe_id)
            head_status, disk_head = self._disk_active_head_status()
            if head_status == "corrupt":
                raise WorkspaceError(
                    "artifact.corrupt_or_stale",
                    f"Generation head is corrupt; refusing ReaderPin for '{safe_id}'.",
                    category="concurrency",
                )
            if self._generations_root is not None:
                # R11-10: On disk-backed stores, authoritative Head + directory existence ALWAYS
                # govern over stale cached "active" state across independent store instances!
                gen_dir = self._generations_root / safe_id
                disk_exists = gen_dir.is_dir() and not gen_dir.is_symlink()
                if (
                    head_status != "valid"
                    or disk_head != safe_id
                    or not disk_exists
                    or state in {"retiring", "deleting"}
                ):
                    if state == "active" and (disk_head != safe_id or not disk_exists):
                        self._states[safe_id] = "retiring"
                    raise WorkspaceError(
                        "workspace.snapshot_expired",
                        f"Generation '{safe_id}' is not active "
                        f"(state={state!r}, head={disk_head!r}); rebind to active Head.",
                        category="concurrency",
                    )
            elif state != "active":
                raise WorkspaceError(
                    "workspace.snapshot_expired",
                    f"Generation '{safe_id}' is not active "
                    f"(state={state!r}, head={disk_head!r}); rebind to active Head.",
                    category="concurrency",
                )
            pin = ReaderPin(
                pin_id=f"pin_{uuid.uuid4().hex[:12]}",
                generation_id=safe_id,
                reader_instance_id=reader_instance_id,
                host_id=host_id,
                boot_id=boot_id,
                process_start_id=process_start_id,
            )
            self._pins.setdefault(safe_id, {})[pin.pin_id] = pin
            pdir = self._pins_dir(safe_id)
            if pdir is not None:
                _write_json_durable(
                    pdir / f"{pin.pin_id}.json",
                    {
                        "pin_id": pin.pin_id,
                        "generation_id": safe_id,
                        "reader_instance_id": reader_instance_id,
                        "host_id": host_id,
                        "boot_id": boot_id,
                        "process_start_id": process_start_id,
                        "pid": os.getpid(),
                    },
                )
            return pin

    def release_pin(self, pin: ReaderPin) -> None:
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=False), self._lock:
            gen_pins = self._pins.get(pin.generation_id)
            if gen_pins:
                gen_pins.pop(pin.pin_id, None)
            pdir = self._pins_dir(pin.generation_id)
            if pdir is not None:
                (pdir / f"{pin.pin_id}.json").unlink(missing_ok=True)

    def retire_generation(self, generation_id: str) -> None:
        """Atomically transition active -> retiring (forbids any new ReaderPin)."""
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=False), self._lock:
            head_status, disk_head = self._disk_active_head_status()
            if head_status == "corrupt":
                return
            if self._states.get(safe_id) == "active" or disk_head != safe_id:
                self._states[safe_id] = "retiring"

    def active_pin_count(self, generation_id: str) -> int:
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=False), self._lock:
            mem_count = len(self._pins.get(safe_id, {}))
            pdir = self._pins_dir(safe_id)
            disk_count = (
                sum(
                    1
                    for p in pdir.iterdir()
                    if p.is_file() and not p.is_symlink() and p.suffix == ".json"
                )
                if pdir is not None and not pdir.is_symlink() and pdir.is_dir()
                else 0
            )
            return max(mem_count, disk_count)

    def try_claim_for_deletion(self, generation_id: str) -> bool:
        """Atomically CAS retiring -> deleting ONLY when authoritative Head & pin checks pass."""
        from chipcompiler.data.step.generation_lock import verify_dir_fd_identity

        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=False) as gen_fd, self._lock:
            if gen_fd is not None and gen_root is not None:
                verify_dir_fd_identity(gen_fd, gen_root, error_cls=GenerationCommitError)
            if self._generations_root is not None:
                head_status, disk_head = self._disk_active_head_status()
                # F02: Suspend destructive GC unless authoritative Head reachability is proven!
                if head_status != "valid" or disk_head == safe_id:
                    return False
            if self._states.get(safe_id) not in {"retiring", None}:
                return False
            if self._pins.get(safe_id) or self._has_disk_pins(safe_id):
                return False
            upath = self._uncertain_path(safe_id)
            if upath is not None and (upath.is_file() or upath.is_symlink()):
                return False
            self._states[safe_id] = "deleting"
            return True

    def abort_deletion_claim(self, generation_id: str) -> None:
        """Release an unfinished deletion claim back to ``retiring`` if GC aborts (R12-02)."""
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        with self._lock:
            if self._states.get(safe_id) == "deleting":
                self._states[safe_id] = "retiring"

    def protected_generations(self) -> set[str]:
        """Return the 3 protected generation classes across memory and disk state."""
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=False), self._lock:
            protected: set[str] = set()
            if self._generations_root is not None:
                head_status, disk_head = self._disk_active_head_status()
                if head_status == "valid" and disk_head is not None:
                    protected.add(disk_head)
                else:
                    # F02: Authoritative Head missing/corrupt/inconsistent -> protect ALL on-disk
                    # generations until recovery establishes reachability.
                    protected.update(self._existing_disk_generations())
            for gen_id, state in self._states.items():
                if state in {"active", "commit_uncertain"} or (
                    state == "retiring" and (self._pins.get(gen_id) or self._has_disk_pins(gen_id))
                ):
                    protected.add(gen_id)
            if (
                self._generations_root is not None
                and not self._generations_root.is_symlink()
                and self._generations_root.is_dir()
            ):
                pins_root = self._generations_root / PINS_DIR_NAME
                if not pins_root.is_symlink() and pins_root.is_dir():
                    for gdir in pins_root.iterdir():
                        if (
                            not gdir.is_symlink()
                            and gdir.is_dir()
                            and any(
                                p.suffix == ".json"
                                for p in gdir.iterdir()
                                if p.is_file() and not p.is_symlink()
                            )
                        ):
                            protected.add(gdir.name)
                uncertain_root = self._generations_root / UNCERTAIN_DIR_NAME
                if not uncertain_root.is_symlink() and uncertain_root.is_dir():
                    for ufile in uncertain_root.iterdir():
                        if not ufile.is_symlink() and ufile.is_file() and ufile.suffix == ".json":
                            protected.add(ufile.stem)
            return protected

    def finalize_deleted(self, generation_id: str) -> None:
        from chipcompiler.data.step.generation_lock import rmtree_in_dir_fd, verify_dir_fd_identity

        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=False) as gen_fd, self._lock:
            if gen_fd is not None and gen_root is not None:
                verify_dir_fd_identity(gen_fd, gen_root, error_cls=GenerationCommitError)
                dir_flags = (
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                )
                try:
                    pins_fd = os.open(PINS_DIR_NAME, dir_flags, dir_fd=gen_fd)
                except OSError:
                    pins_fd = -1
                if pins_fd >= 0:
                    try:
                        with suppress(OSError, WorkspaceError):
                            rmtree_in_dir_fd(
                                pins_fd,
                                safe_id,
                                missing_ok=True,
                                error_cls=GenerationCommitError,
                            )
                    finally:
                        os.close(pins_fd)
            self._states.pop(safe_id, None)
            self._pins.pop(safe_id, None)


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
        missing valid required fields, raises ``WorkspaceError`` so callers fail closed
        instead of falling back to legacy output paths (P0-N04).
        """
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
    ) -> CommitResult:
        """Execute ADR-D2 5-step durable commit with cross-process flock Head CAS (P0-N04)."""
        safe_attempt_id = _validate_generation_id(attempt_id, label="attempt_id")
        if previous_active_generation_id is not None:
            _validate_generation_id(
                previous_active_generation_id, label="previous_active_generation_id"
            )
        self.ensure_write_safe(
            proc_mounts_text=proc_mounts_text,
            has_distributed_mutex=has_distributed_mutex,
        )
        # F01: Validate roots BEFORE acquiring cross-process store lock!
        if self.staging_root.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Staging root is a symlink: {self.staging_root}",
                category="contract",
            )
        if self.generations_root.is_symlink():
            raise GenerationCommitError(
                "artifact.symlink_forbidden",
                f"Generations root is a symlink: {self.generations_root}",
                category="contract",
            )
        with _cross_process_store_lock(self.generations_root) as gen_fd:
            assert gen_fd is not None
            return self._commit_generation_locked(
                safe_attempt_id,
                gen_fd=gen_fd,
                writer_generation=writer_generation,
                upstream_generation_ids=upstream_generation_ids,
                previous_active_generation_id=previous_active_generation_id,
            )

    def _commit_generation_locked(
        self,
        attempt_id: str,
        *,
        gen_fd: int,
        writer_generation: int | None = None,
        upstream_generation_ids: Mapping[str, str] | None = None,
        previous_active_generation_id: str | None = None,
    ) -> CommitResult:
        from chipcompiler.data.step.generation_lock import (
            _raise_dir_open_error,
            open_dir_nofollow,
            verify_dir_fd_identity,
        )
        from chipcompiler.data.step.generation_staging import write_json_in_dir_fd

        verify_dir_fd_identity(gen_fd, self.generations_root, error_cls=GenerationCommitError)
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

        # R12-02: Anchor BOTH staging parent and staging attempt directory FDs BEFORE Pass 1 so we
        # fence against directory substitution between validation, sealing, rename, and Head write.
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            staging_root_fd = open_dir_nofollow(
                self.staging_root.parent,
                (self.staging_root.name,),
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

            verify_dir_fd_identity(staging_attempt_fd, staging_dir, error_cls=GenerationCommitError)

            # Pass 2: Only AFTER complete read-only validation succeeds, remove any single-link
            # pre-existing root manifest, fsync/hash files, and create manifest exclusively.
            if preexisting_root_manifest is not None:
                os.unlink(MANIFEST_NAME, dir_fd=staging_attempt_fd)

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

            # Step 2: Write and fsync artifact-manifest.v1.json inside staging_attempt_fd via
            # O_CREAT|O_EXCL|O_NOFOLLOW and seal its exact SHA-256 digest before rename (R12-02).
            manifest = ArtifactManifest(
                schema_version=1,
                step_id=self.step_id,
                attempt_id=attempt_id,
                writer_generation=next_writer_gen,
                upstream_generation_ids=dict(upstream_generation_ids or {}),
                files=tuple(entries),
            )
            manifest_path = staging_dir / MANIFEST_NAME
            manifest_bytes = (
                json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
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
                0o644,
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

            # Step 3: fsync validated staging attempt directory itself.
            os.fsync(staging_attempt_fd)

            # Step 4: Atomic same-filesystem rename directly into locked gen_fd + identity fence
            # (R11-02 / R12-02: verify BOTH staging attempt inode AND generations root identity).
            verify_dir_fd_identity(gen_fd, self.generations_root, error_cls=GenerationCommitError)
            verify_dir_fd_identity(
                staging_root_fd, self.staging_root, error_cls=GenerationCommitError
            )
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

            # Step 4b (R12-02): Re-verify destination directory inode AND exact sealed manifest
            # digest directly via gen_fd BEFORE publishing Head so rename-boundary substitution
            # can NEVER publish an unvalidated manifest!
            verify_dir_fd_identity(gen_fd, self.generations_root, error_cls=GenerationCommitError)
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
                try:
                    with os.fdopen(pub_mfd, "rb") as pmf:
                        published_manifest_bytes = pmf.read()
                except Exception:
                    raise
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

        target_dir = self.generations_root / attempt_id
        verify_dir_fd_identity(gen_fd, self.generations_root, error_cls=GenerationCommitError)
        final_manifest = ArtifactManifest.from_file(target_dir / MANIFEST_NAME)
        if final_manifest.manifest_sha256 != sealed_manifest_sha256:
            raise GenerationCommitError(
                "workspace.revision_conflict",
                f"Published manifest digest diverged before Head write for '{attempt_id}'",
                category="concurrency",
            )

        # Step 5: Persist authoritative Head atomically inside locked gen_fd & retire prior Head.
        head = GenerationHead(
            schema_version=1,
            step_id=self.step_id,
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
            expected_dir_path=self.generations_root,
            error_cls=GenerationCommitError,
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
        """3-class reachability GC across memory & persistent disk pin/head/uncertain state under
        cross-process lock.

        Fails closed (suspending destructive GC and preserving all on-disk generations) whenever
        authoritative Head reachability cannot be verified (F02).
        """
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
            from chipcompiler.data.step.generation_lock import (
                rmtree_in_dir_fd,
                verify_dir_fd_identity,
            )

            verify_dir_fd_identity(gen_fd, self.generations_root, error_cls=GenerationCommitError)
            all_gen_ids: list[str] = []
            for entry_name in sorted(os.listdir(gen_fd)):
                if entry_name.startswith("."):
                    continue
                try:
                    entry_st = os.lstat(entry_name, dir_fd=gen_fd)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(entry_st.st_mode) and not stat.S_ISLNK(entry_st.st_mode):
                    all_gen_ids.append(entry_name)
            if not all_gen_ids:
                return [], []

            # F02: Establish authoritative Head + manifest reachability BEFORE deleting anything.
            try:
                head = self.read_head()
                if head is None:
                    return [], all_gen_ids
                verify_generation_head_and_manifest(
                    self.step_dir,
                    head,
                    expected_step_id=self.step_id,
                )
            except WorkspaceError:
                return [], all_gen_ids

            verify_dir_fd_identity(gen_fd, self.generations_root, error_cls=GenerationCommitError)
            protected = self.pin_registry.protected_generations()
            protected_inodes: set[tuple[int, int]] = set()
            for gen_id in protected:
                m_path = self.generations_root / gen_id / MANIFEST_NAME
                if m_path.is_symlink():
                    return [], all_gen_ids
                if m_path.exists():
                    try:
                        manifest = ArtifactManifest.from_file(m_path)
                    except WorkspaceError:
                        return [], all_gen_ids
                    for item in manifest.files:
                        protected_inodes.add((item.dev, item.ino))

            deleted: list[str] = []
            retained: list[str] = []
            for gen_id in all_gen_ids:
                if gen_id in protected:
                    retained.append(gen_id)
                    continue
                if not self.pin_registry.try_claim_for_deletion(gen_id):
                    retained.append(gen_id)
                    continue
                # R12-02: Re-verify locked gen_fd identity right before deletion AND delete
                # strictly via dir_fd (NEVER shutil.rmtree by pathname!).
                try:
                    verify_dir_fd_identity(
                        gen_fd, self.generations_root, error_cls=GenerationCommitError
                    )
                    rmtree_in_dir_fd(
                        gen_fd,
                        gen_id,
                        expected_parent_path=self.generations_root,
                        error_cls=GenerationCommitError,
                    )
                except BaseException:
                    self.pin_registry.abort_deletion_claim(gen_id)
                    raise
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
