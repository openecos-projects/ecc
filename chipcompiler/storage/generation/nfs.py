"""NFS lock safety probe, durable metadata I/O, and generation ID validation."""

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.verify import (
    HEAD_NAME,
    ensure_no_symlink_components,
    generation_store_lock,
    normalize_artifact_relpath,
    sha256_file,
    validate_single_component,
)

PINS_DIR_NAME = ".pins"
UNCERTAIN_DIR_NAME = ".uncertain"
EXTERNAL_STORAGE_MUTEX_ENV = "ECC_STORAGE_EXTERNAL_MUTEX"


def _external_distributed_mutex_enabled() -> bool:
    return os.environ.get(EXTERNAL_STORAGE_MUTEX_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


class GenerationCommitError(WorkspaceError):
    """Raised when an immutable generation commit or NFS probe fails."""


@contextmanager
def _cross_process_store_lock(
    generations_root: Path | None,
    *,
    create: bool = True,
    blocking: bool = True,
) -> Iterator[int | None]:
    """Reentrant-safe cross-process POSIX flock around Head CAS, ReaderPin, and GC (P0-N04)."""
    with generation_store_lock(
        generations_root,
        create=create,
        blocking=blocking,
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
    has_distributed_mutex: bool | None = None,
) -> NfsCapabilityReport:
    """Inspect mount options for *path* and fail closed on unverified or nolock NFS (P0-N04)."""
    effective_mutex = (
        _external_distributed_mutex_enabled()
        if has_distributed_mutex is None
        else has_distributed_mutex
    )
    resolved = str(path.resolve())
    if proc_mounts_text is None:
        try:
            proc_mounts_text = Path("/proc/mounts").read_text(encoding="utf-8")
        except OSError as exc:
            if effective_mutex:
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
        if effective_mutex:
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
    if unsafe_local_lock and not effective_mutex:
        return NfsCapabilityReport(
            is_nfs=True,
            mount_point=mount_point,
            mount_options=options,
            has_cross_host_flock=False,
            reason=(
                f"NFS mount '{mount_point}' uses unsupported lock mode "
                f"({','.join(sorted(opt_set & {'nolock', 'local_lock=all', 'local_lock=flock'}))}) "
                "without an external distributed mutex or single-writer proxy "
                f"(set {EXTERNAL_STORAGE_MUTEX_ENV}=1 only when an external mutex/single-writer "
                "coordinator guarantees mutual exclusion)."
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
    if path.parent.is_symlink() or path.is_symlink():
        raise GenerationCommitError(
            "artifact.symlink_forbidden",
            f"Refusing durable JSON write through symlink: {path}",
            category="contract",
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    parent_fd = os.open(
        path.parent,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        from chipcompiler.storage.generation.staging import write_json_in_dir_fd

        write_json_in_dir_fd(
            parent_fd,
            path.name,
            payload,
            expected_dir_path=path.parent,
            mode=0o600,
            error_cls=GenerationCommitError,
        )
    finally:
        os.close(parent_fd)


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
