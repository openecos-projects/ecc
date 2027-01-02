"""Cross-process reader pins and COMMIT_UNCERTAIN reachability registry."""

import errno
import os
import stat
import threading
import time
import uuid
from collections.abc import Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.lock import thread_lock
from chipcompiler.storage.generation.nfs import (
    PINS_DIR_NAME,
    UNCERTAIN_DIR_NAME,
    GenerationCommitError,
    _cross_process_store_lock,
    _validate_generation_id,
)
from chipcompiler.storage.generation.paths import (
    _raise_dir_open_error,
    open_dir_nofollow,
    verify_dir_fd_identity,
)
from chipcompiler.storage.generation.staging import write_json_in_dir_fd
from chipcompiler.storage.generation.tree import rmtree_in_dir_fd
from chipcompiler.storage.generation.verify import (
    read_generation_head,
    verify_generation_head_and_manifest,
)


def _open_gen_subdir_nofollow(
    gen_fd: int,
    parts: Sequence[str],
    *,
    create: bool,
    error_cls: type[WorkspaceError] = GenerationCommitError,
) -> int | None:
    """Traverse/create subdirectories strictly anchored at ``gen_fd`` with ``O_NOFOLLOW``."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.dup(gen_fd)
    try:
        for part in parts:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    os.close(cur_fd)
                    return None
                with suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=cur_fd)
                try:
                    next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    _raise_dir_open_error(
                        exc,
                        part,
                        path_for_lstat=part,
                        dir_fd=cur_fd,
                        error_cls=error_cls,
                        category="contract",
                    )
            except OSError as exc:
                _raise_dir_open_error(
                    exc,
                    part,
                    path_for_lstat=part,
                    dir_fd=cur_fd,
                    error_cls=error_cls,
                    category="contract",
                )
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def require_unpinned(gen_fd: int) -> None:
    """Reject a full reset while any reader holds a pin under the locked store."""
    pins_fd = _open_gen_subdir_nofollow(gen_fd, (PINS_DIR_NAME,), create=False)
    if pins_fd is None:
        return
    try:
        for name in os.listdir(pins_fd):
            generation_fd = _open_gen_subdir_nofollow(pins_fd, (name,), create=False)
            if generation_fd is None:
                continue
            try:
                if os.listdir(generation_fd):
                    raise BlockingIOError(f"Generation {name!r} is pinned by a reader")
            finally:
                os.close(generation_fd)
    finally:
        os.close(pins_fd)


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
    """Atomic mutex + persistent on-disk pin/uncertain mirror coordinating ReaderPin and GC."""

    def __init__(self, generations_root: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._generations_root = generations_root
        self._states: dict[str, str] = {}
        self._pins: dict[str, dict[str, ReaderPin]] = {}

    def bind_generations_root(self, generations_root: Path) -> None:
        with self._lock:
            self._generations_root = generations_root

    def _get_generations_root(self, *, blocking: bool = True) -> Path | None:
        with thread_lock(self._lock, blocking=blocking):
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
        if pdir is None:
            return False
        if (
            self._generations_root is not None
            and (self._generations_root / PINS_DIR_NAME).is_symlink()
        ) or pdir.is_symlink():
            return True
        if not pdir.is_dir():
            return False
        return any(p.is_symlink() or (p.is_file() and p.suffix == ".json") for p in pdir.iterdir())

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
        """Persist a durable COMMIT_UNCERTAIN marker anchored to ``gen_fd`` (R13-03/R21-02)."""
        safe_id = _validate_generation_id(
            generation_id,
            label="generation_id",
            error_cls=WorkspaceError,
            category="auth_security",
        )
        gen_root = self._get_generations_root()
        with _cross_process_store_lock(gen_root, create=True) as gen_fd, self._lock:
            if gen_fd is not None and gen_root is not None:
                verify_dir_fd_identity(gen_fd, gen_root, error_cls=GenerationCommitError)
                ufd = _open_gen_subdir_nofollow(gen_fd, (UNCERTAIN_DIR_NAME,), create=True)
                assert ufd is not None
                try:
                    write_json_in_dir_fd(
                        ufd,
                        f"{safe_id}.json",
                        {"generation_id": safe_id, "marked_at": time.time()},
                        mode=0o600,
                        error_cls=GenerationCommitError,
                    )
                finally:
                    os.close(ufd)
            self._states[safe_id] = "commit_uncertain"

    def clear_commit_uncertain(self, generation_id: str) -> None:
        """Remove a COMMIT_UNCERTAIN marker anchored strictly to ``gen_fd`` (R13-03/R21-02)."""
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
                ufd = _open_gen_subdir_nofollow(gen_fd, (UNCERTAIN_DIR_NAME,), create=False)
                if ufd is not None:
                    try:
                        fname = f"{safe_id}.json"
                        try:
                            ust = os.lstat(fname, dir_fd=ufd)
                        except FileNotFoundError:
                            ust = None
                        if ust is not None:
                            if stat.S_ISLNK(ust.st_mode) or not stat.S_ISREG(ust.st_mode):
                                raise GenerationCommitError(
                                    "artifact.symlink_forbidden",
                                    f"Uncertain marker '{fname}' is not a regular file.",
                                    category="contract",
                                )
                            try:
                                os.unlink(fname, dir_fd=ufd)
                            except OSError as exc:
                                if exc.errno != errno.ENOENT:
                                    raise
                            with suppress(OSError):
                                os.fsync(ufd)
                    finally:
                        os.close(ufd)
            if self._states.get(safe_id) == "commit_uncertain":
                self._states.pop(safe_id, None)

    def acquire_pin(
        self,
        generation_id: str,
        *,
        reader_instance_id: str,
        blocking: bool = True,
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
        gen_root = self._get_generations_root(blocking=blocking)
        with (
            _cross_process_store_lock(gen_root, create=True, blocking=blocking) as gen_fd,
            thread_lock(self._lock, blocking=blocking),
        ):
            state = self._states.get(safe_id)
            head_status, disk_head = self._disk_active_head_status()
            if head_status == "corrupt":
                raise WorkspaceError(
                    "artifact.corrupt_or_stale",
                    f"Generation head is corrupt; refusing ReaderPin for '{safe_id}'.",
                    category="concurrency",
                )
            if self._generations_root is not None:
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
            if gen_fd is not None and gen_root is not None:
                verify_dir_fd_identity(gen_fd, gen_root, error_cls=GenerationCommitError)
                pfd = _open_gen_subdir_nofollow(gen_fd, (PINS_DIR_NAME, safe_id), create=True)
                assert pfd is not None
                try:
                    write_json_in_dir_fd(
                        pfd,
                        f"{pin.pin_id}.json",
                        {
                            "pin_id": pin.pin_id,
                            "generation_id": safe_id,
                            "reader_instance_id": reader_instance_id,
                            "host_id": host_id,
                            "boot_id": boot_id,
                            "process_start_id": process_start_id,
                            "pid": os.getpid(),
                        },
                        mode=0o600,
                        error_cls=GenerationCommitError,
                    )
                finally:
                    os.close(pfd)
            self._pins.setdefault(safe_id, {})[pin.pin_id] = pin
            return pin

    def release_pin(self, pin: ReaderPin, *, blocking: bool = True) -> None:
        gen_root = self._get_generations_root()
        with ExitStack() as stack:
            try:
                gen_fd = stack.enter_context(
                    _cross_process_store_lock(gen_root, create=False, blocking=blocking)
                )
            except BlockingIOError:
                if blocking or gen_root is None:
                    raise
                # A reader is done with the generation. Removing only its own
                # unique marker is safe even if GC observes the pin concurrently.
                gen_fd = open_dir_nofollow(gen_root, error_cls=GenerationCommitError)
                stack.callback(os.close, gen_fd)
            with self._lock:
                gen_pins = self._pins.get(pin.generation_id, {})
                owned = gen_pins.get(pin.pin_id) == pin
                if owned:
                    del gen_pins[pin.pin_id]
            if gen_fd is None or gen_root is None:
                return
            # A peer must still reject unsafe markers, but may not unlink another reader's pin.
            generation = _validate_generation_id(pin.generation_id, label="generation_id")
            pin_id = _validate_generation_id(pin.pin_id, label="pin_id")
            verify_dir_fd_identity(gen_fd, gen_root, error_cls=GenerationCommitError)
            pfd = _open_gen_subdir_nofollow(gen_fd, (PINS_DIR_NAME, generation), create=False)
            if pfd is None:
                return
            stack.callback(os.close, pfd)
            fname = f"{pin_id}.json"
            with suppress(FileNotFoundError):
                if not stat.S_ISREG(os.lstat(fname, dir_fd=pfd).st_mode):
                    raise GenerationCommitError(
                        "artifact.symlink_forbidden",
                        f"Pin marker '{fname}' is not a regular file.",
                        category="contract",
                    )
                if owned:
                    os.unlink(fname, dir_fd=pfd)
                    os.fsync(pfd)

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
                if head_status != "valid" or disk_head == safe_id:
                    return False
            if self._states.get(safe_id) not in {"retiring", None}:
                return False
            if self._generations_root is not None:
                pins_root = self._generations_root / PINS_DIR_NAME
                uncertain_root = self._generations_root / UNCERTAIN_DIR_NAME
                gen_pdir = pins_root / safe_id
                if pins_root.is_symlink() or uncertain_root.is_symlink() or gen_pdir.is_symlink():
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
                if pins_root.is_symlink():
                    protected.update(self._existing_disk_generations())
                elif pins_root.is_dir():
                    for gdir in pins_root.iterdir():
                        if gdir.is_symlink():
                            protected.update(self._existing_disk_generations())
                        elif gdir.is_dir() and any(
                            p.is_symlink() or (p.is_file() and p.suffix == ".json")
                            for p in gdir.iterdir()
                        ):
                            protected.add(gdir.name)
                uncertain_root = self._generations_root / UNCERTAIN_DIR_NAME
                if uncertain_root.is_symlink():
                    protected.update(self._existing_disk_generations())
                elif uncertain_root.is_dir():
                    for ufile in uncertain_root.iterdir():
                        if ufile.is_symlink():
                            protected.update(self._existing_disk_generations())
                        elif ufile.is_file() and ufile.suffix == ".json":
                            protected.add(ufile.stem)
            return protected

    def finalize_deleted(self, generation_id: str) -> None:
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
