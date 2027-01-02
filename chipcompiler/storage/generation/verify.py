"""Generation head, manifest and single-FD artifact verification."""

import errno
import hashlib
import math
import os
import stat
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, Literal

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.lock import (
    HEAD_NAME,
    MANIFEST_NAME,
    STORE_LOCK_NAME,
    ensure_no_symlink_components,
    ensure_subdir_nofollow,
    generation_store_lock,
    normalize_artifact_relpath,
    open_dir_nofollow,
    validate_single_component,
)
from chipcompiler.storage.generation.metadata import (
    _MAX_SAFE_INT,
    _SHA256_RE,
    ArtifactEntry,
    ArtifactManifest,
    GenerationHead,
    _corrupt_metadata,
    _is_strict_int,
    _loads_json_strict,
    parse_manifest_bytes,
)
from chipcompiler.storage.generation.staging import (
    copy_file_to_staging_nofollow,
    write_staged_bytes_nofollow,
)

__all__ = [
    "HEAD_NAME",
    "MANIFEST_NAME",
    "STORE_LOCK_NAME",
    "ArtifactEntry",
    "ArtifactManifest",
    "GenerationHead",
    "SealedInodeMode",
    "checked_generation_dir",
    "copy_file_to_staging_nofollow",
    "ensure_no_symlink_components",
    "ensure_subdir_nofollow",
    "generation_store_lock",
    "normalize_artifact_relpath",
    "open_dir_nofollow",
    "parse_manifest_bytes",
    "read_generation_head",
    "read_verified_artifact_bytes",
    "sha256_file",
    "validate_single_component",
    "verify_artifact_entry_file",
    "verify_generation_head_and_manifest",
    "write_staged_bytes_nofollow",
]

_HEAD_REQUIRED_KEYS = frozenset(
    {
        "schema_version",
        "step_id",
        "active_generation_id",
        "writer_generation",
        "manifest_sha256",
        "updated_at",
    }
)


def sha256_file(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def read_generation_head(
    step_dir: Path,
    *,
    expected_step_id: str | None = None,
) -> GenerationHead | None:
    """Read authoritative persistent Head from ``<step_dir>/.generations/head.json``.

    Requires all 6 canonical Head fields to be present with valid types (R10-02 / R10-07).
    """
    gen_root = step_dir / ".generations"
    if gen_root.is_symlink():
        raise WorkspaceError(
            "artifact.symlink_forbidden",
            f"Generations root is a symlink: {gen_root}",
            category="auth_security",
        )
    head_path = gen_root / HEAD_NAME
    if not head_path.exists() and not head_path.is_symlink():
        return None
    if head_path.is_symlink() or not head_path.is_file():
        raise _corrupt_metadata("Generation head", str(head_path), "is not a regular file")
    try:
        raw_bytes = head_path.read_bytes()
    except OSError as exc:
        raise _corrupt_metadata("Generation head", str(head_path), f"unreadable: {exc}") from exc

    data = _loads_json_strict(raw_bytes, label="Generation head", source=str(head_path))
    if not isinstance(data, dict):
        raise _corrupt_metadata("Generation head", str(head_path), "must be a JSON object")

    missing = _HEAD_REQUIRED_KEYS - set(data.keys())
    if missing:
        raise _corrupt_metadata(
            "Generation head", str(head_path), f"missing required keys: {sorted(missing)}"
        )

    raw_sv = data["schema_version"]
    if not _is_strict_int(raw_sv) or raw_sv != 1:
        raise _corrupt_metadata(
            "Generation head", str(head_path), f"invalid schema_version: {raw_sv!r}"
        )
    try:
        active_id = validate_single_component(
            data["active_generation_id"],
            label="head active_generation_id",
            forbid_dot_prefix=True,
            forbidden_names=(HEAD_NAME,),
            max_length=128,
            category="concurrency",
        )
    except WorkspaceError as exc:
        raise _corrupt_metadata("Generation head", str(head_path), str(exc)) from exc

    raw_step_id = data["step_id"]
    if not isinstance(raw_step_id, str) or not raw_step_id.strip():
        raise _corrupt_metadata("Generation head", str(head_path), "missing valid step_id")
    step_id = raw_step_id.strip()
    if expected_step_id is not None and expected_step_id != "step" and step_id != expected_step_id:
        raise _corrupt_metadata(
            "Generation head",
            str(head_path),
            f"step_id '{step_id}' != expected '{expected_step_id}'",
        )

    raw_manifest_sha = data["manifest_sha256"]
    if (
        not isinstance(raw_manifest_sha, str)
        or _SHA256_RE.fullmatch(raw_manifest_sha.strip()) is None
    ):
        raise _corrupt_metadata("Generation head", str(head_path), "invalid sha256 manifest_sha256")

    raw_writer_gen = data["writer_generation"]
    if not _is_strict_int(raw_writer_gen) or not (1 <= raw_writer_gen <= _MAX_SAFE_INT):
        raise _corrupt_metadata(
            "Generation head", str(head_path), f"invalid writer_generation: {raw_writer_gen!r}"
        )

    raw_updated = data["updated_at"]
    if isinstance(raw_updated, bool) or not isinstance(raw_updated, (int, float)):
        raise _corrupt_metadata(
            "Generation head", str(head_path), f"invalid updated_at: {raw_updated!r}"
        )
    try:
        updated_at = float(raw_updated)
    except (OverflowError, ValueError) as exc:
        raise _corrupt_metadata(
            "Generation head", str(head_path), f"updated_at overflow: {exc}"
        ) from exc
    if not math.isfinite(updated_at):
        raise _corrupt_metadata(
            "Generation head", str(head_path), f"non-finite updated_at: {raw_updated!r}"
        )

    return GenerationHead(
        schema_version=raw_sv,
        step_id=step_id,
        active_generation_id=active_id,
        writer_generation=raw_writer_gen,
        manifest_sha256=raw_manifest_sha.strip(),
        updated_at=updated_at,
    )


def checked_generation_dir(generations_root: Path, generation_id: str) -> Path:
    """Validate *generations_root* and *generation_id* and return the resolved generation dir."""
    if generations_root.is_symlink():
        raise WorkspaceError(
            "artifact.symlink_forbidden",
            f"Generations root is a symlink: {generations_root}",
            category="auth_security",
        )
    safe_id = validate_single_component(
        generation_id,
        label="generation_id",
        forbid_dot_prefix=True,
        forbidden_names=(HEAD_NAME,),
        max_length=128,
        category="auth_security",
    )
    raw_gen_dir = generations_root / safe_id
    if raw_gen_dir.is_symlink():
        raise WorkspaceError(
            "artifact.symlink_forbidden",
            f"Generation directory is a symlink: {safe_id}",
            category="auth_security",
        )
    gen_root_real = generations_root.resolve()
    gen_dir = raw_gen_dir.resolve()
    if gen_dir.parent != gen_root_real or not gen_dir.is_relative_to(gen_root_real):
        raise WorkspaceError(
            "artifact.path_traversal",
            f"Generation path escapes generations root: {safe_id}",
            category="auth_security",
        )
    return gen_dir


def verify_generation_head_and_manifest(
    step_dir: Path,
    head: GenerationHead,
    *,
    expected_step_id: str | None = None,
) -> tuple[Path, ArtifactManifest]:
    """Verify Head's generation dir, manifest schema, attempt, step, writer_generation & digest."""
    gen_dir = checked_generation_dir(step_dir / ".generations", head.active_generation_id)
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
    manifest = ArtifactManifest.from_file(manifest_path)
    if manifest.attempt_id != head.active_generation_id:
        raise _corrupt_metadata(
            "Generation manifest",
            str(manifest_path),
            f"attempt_id '{manifest.attempt_id}' != head '{head.active_generation_id}'",
        )
    if not head.step_id or manifest.step_id != head.step_id:
        raise _corrupt_metadata(
            "Generation manifest",
            str(manifest_path),
            f"step_id '{manifest.step_id}' != head '{head.step_id}'",
        )
    if (
        expected_step_id is not None
        and expected_step_id != "step"
        and head.step_id != expected_step_id
    ):
        raise _corrupt_metadata(
            "Generation head",
            str(step_dir / ".generations" / HEAD_NAME),
            f"step_id '{head.step_id}' != expected '{expected_step_id}'",
        )
    if manifest.writer_generation != head.writer_generation:
        raise _corrupt_metadata(
            "Generation manifest",
            str(manifest_path),
            f"writer_generation {manifest.writer_generation} != head {head.writer_generation}",
        )
    if not head.manifest_sha256 or manifest.manifest_sha256 != head.manifest_sha256:
        raise _corrupt_metadata(
            "Generation manifest",
            str(manifest_path),
            f"digest mismatch for generation '{head.active_generation_id}'",
        )
    return gen_dir, manifest


SealedInodeMode = Literal["none", "new_commit", "prior_generation"]


def _sealed_inode_valid(
    st: os.stat_result,
    entry: ArtifactEntry,
    mode: SealedInodeMode,
    *,
    allow_shared_inode: bool = False,
) -> bool:
    if mode == "none":
        return True
    original = (st.st_dev, st.st_ino) == (entry.dev, entry.ino)
    if mode == "prior_generation":
        # A private relocated copy is authenticated by the same FD's full digest below.
        return original or st.st_nlink == 1
    return original and (allow_shared_inode or st.st_nlink == 1)


def verify_artifact_entry_file(
    gen_dir: Path,
    generation_id: str,
    entry: ArtifactEntry,
    *,
    sink: BinaryIO | None = None,
    require_sealed_inode: bool = False,
    allow_shared_inode: bool = False,
    inode_mode: SealedInodeMode = "none",
) -> Path:
    """Open, ``fstat``, and stream-hash *entry* through ONE ``O_NOFOLLOW`` descriptor.

    The optional sink receives exactly the hashed chunks. Its contents are
    usable only after verification succeeds.
    """
    normalized = normalize_artifact_relpath(entry.relative_path)
    parts = normalized.split("/")
    try:
        parent_fd = open_dir_nofollow(gen_dir, parts[:-1], create=False, category="auth_security")
    except FileNotFoundError as exc:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Artifact '{entry.relative_path}' parent directory missing in '{generation_id}'.",
            category="concurrency",
        ) from exc
    try:
        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(parts[-1], open_flags, dir_fd=parent_fd)
        except FileNotFoundError as exc:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Artifact '{entry.relative_path}' is missing on disk in '{generation_id}'.",
                category="concurrency",
            ) from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise WorkspaceError(
                    "artifact.symlink_forbidden",
                    f"Symlink forbidden in artifact path: {entry.relative_path}",
                    category="auth_security",
                ) from exc
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Artifact '{entry.relative_path}' could not be opened: {exc}",
                category="concurrency",
            ) from exc
    finally:
        os.close(parent_fd)

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Artifact '{entry.relative_path}' is not a regular file in '{generation_id}'.",
                category="concurrency",
            )
        effective_mode: SealedInodeMode = "new_commit" if require_sealed_inode else inode_mode
        if not _sealed_inode_valid(
            st, entry, effective_mode, allow_shared_inode=allow_shared_inode
        ):
            raise WorkspaceError(
                "workspace.revision_conflict",
                f"Artifact '{entry.relative_path}' failed sealed-inode immutability check "
                f"(nlink={st.st_nlink}, mode={oct(stat.S_IMODE(st.st_mode))}) in "
                f"'{generation_id}'.",
                category="concurrency",
            )
        hasher = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, 1024 * 1024):
            total += len(chunk)
            if total > entry.size_bytes:
                break
            hasher.update(chunk)
            if sink is not None and sink.write(chunk) != len(chunk):
                raise OSError("short write while copying artifact")
        post_st = os.fstat(fd)
        if (
            (post_st.st_dev, post_st.st_ino) != (st.st_dev, st.st_ino)
            or post_st.st_size != st.st_size
            or post_st.st_ctime_ns != st.st_ctime_ns
            or post_st.st_mtime_ns != st.st_mtime_ns
            or (effective_mode == "new_commit" and not allow_shared_inode and post_st.st_nlink != 1)
        ):
            raise WorkspaceError(
                "workspace.revision_conflict",
                f"Artifact '{entry.relative_path}' mutated concurrently during verification "
                f"in '{generation_id}'.",
                category="concurrency",
            )
    except OSError as exc:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Artifact '{entry.relative_path}' verification I/O failed: {exc}",
            category="concurrency",
        ) from exc
    finally:
        os.close(fd)

    if (
        st.st_size != entry.size_bytes
        or total != entry.size_bytes
        or hasher.hexdigest() != entry.sha256
    ):
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Artifact '{entry.relative_path}' checksum mismatch in '{generation_id}'.",
            category="concurrency",
        )
    target = (gen_dir / normalized).resolve()
    if not target.is_relative_to(gen_dir.resolve()):
        raise WorkspaceError(
            "artifact.path_traversal",
            f"Artifact path escapes generation root: {entry.relative_path}",
            category="auth_security",
        )
    return target


def read_verified_artifact_bytes(
    gen_dir: Path,
    generation_id: str,
    entry: ArtifactEntry,
) -> tuple[Path, bytes]:
    """Open, read, and hash *entry* through ONE ``O_NOFOLLOW`` descriptor, returning verified
    bytes.
    """
    buffer = BytesIO()
    path = verify_artifact_entry_file(gen_dir, generation_id, entry, sink=buffer)
    return path, buffer.getvalue()
