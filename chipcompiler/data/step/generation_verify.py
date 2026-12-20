"""Lower-layer Generation Head, frozen Manifest schema, and single-FD artifact verification.

Lives in ``chipcompiler.data`` with ZERO imports from ``chipcompiler.engine``, ``cli``,
``project``, or ``analysis``. Re-exports locking and staging primitives from
``generation_lock`` and ``generation_staging`` for callers that import from one module.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chipcompiler.data.step.generation_lock import (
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
from chipcompiler.data.step.generation_staging import (
    copy_file_to_staging_nofollow,
    write_staged_bytes_nofollow,
)
from chipcompiler.diagnostics.core.model import WorkspaceError

__all__ = [
    "HEAD_NAME",
    "MANIFEST_NAME",
    "STORE_LOCK_NAME",
    "ArtifactEntry",
    "ArtifactManifest",
    "GenerationHead",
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

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# Exact frozen relative_path regex from contracts/artifact-manifest.v1.schema.json (R10-07).
_FROZEN_RELPATH_RE = re.compile(r"^(?!/)(?!.*\.\.(?:/|$)).+$")
_MAX_SAFE_INT = 9_007_199_254_740_991
_MAX_JSON_NUMBER_CHARS = 32
_MANIFEST_ALLOWED_KEYS = frozenset(
    {
        "schema_version",
        "step_id",
        "attempt_id",
        "writer_generation",
        "upstream_generation_ids",
        "files",
    }
)
_MANIFEST_ENTRY_ALLOWED_KEYS = frozenset({"relative_path", "sha256", "size_bytes", "dev", "ino"})
_MANIFEST_ENTRY_REQUIRED_KEYS = frozenset({"relative_path", "sha256", "size_bytes"})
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


def _is_strict_int(value: object) -> bool:
    return type(value) is int


def _corrupt_metadata(label: str, source: str, detail: str) -> WorkspaceError:
    return WorkspaceError(
        "artifact.corrupt_or_stale",
        f"{label} '{source}' is corrupt: {detail}",
        category="concurrency",
    )


def _loads_json_strict(raw_bytes: bytes, *, label: str, source: str) -> Any:
    """Decode UTF-8 JSON while converting huge ints, inf/NaN, and deep nesting to WorkspaceError."""

    def _parse_int(token: str) -> int:
        if len(token) > _MAX_JSON_NUMBER_CHARS:
            raise ValueError(f"integer literal exceeds safe digit limit ({len(token)} chars)")
        return int(token)

    def _parse_float(token: str) -> float:
        if len(token) > _MAX_JSON_NUMBER_CHARS * 2:
            raise ValueError(f"float literal exceeds safe digit limit ({len(token)} chars)")
        val = float(token)
        if not math.isfinite(val):
            raise ValueError(f"non-finite float literal: {token!r}")
        return val

    def _parse_constant(token: str) -> Any:
        raise ValueError(f"non-standard JSON constant forbidden: {token!r}")

    try:
        return json.loads(
            raw_bytes.decode("utf-8"),
            parse_int=_parse_int,
            parse_float=_parse_float,
            parse_constant=_parse_constant,
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        OverflowError,
        RecursionError,
    ) as exc:
        raise _corrupt_metadata(label, source, f"invalid JSON: {exc}") from exc


def sha256_file(file_path: Path) -> str:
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
    def from_bytes(cls, raw_bytes: bytes, *, source: str = MANIFEST_NAME) -> ArtifactManifest:
        return parse_manifest_bytes(raw_bytes, source=source)

    @classmethod
    def from_file(cls, manifest_path: Path) -> ArtifactManifest:
        if manifest_path.is_symlink():
            raise WorkspaceError(
                "artifact.symlink_forbidden",
                f"Generation manifest '{manifest_path}' is a symlink.",
                category="auth_security",
            )
        try:
            raw_bytes = manifest_path.read_bytes()
        except OSError as exc:
            raise _corrupt_metadata(
                "Generation manifest", str(manifest_path), f"could not be read: {exc}"
            ) from exc
        return parse_manifest_bytes(raw_bytes, source=str(manifest_path))


@dataclass(frozen=True)
class GenerationHead:
    schema_version: int
    step_id: str
    active_generation_id: str
    writer_generation: int
    manifest_sha256: str
    updated_at: float


def parse_manifest_bytes(raw_bytes: bytes, *, source: str = MANIFEST_NAME) -> ArtifactManifest:
    """Strictly parse and validate *raw_bytes* against ``artifact-manifest.v1.schema.json``."""
    data = _loads_json_strict(raw_bytes, label="Generation manifest", source=source)
    if not isinstance(data, dict):
        raise _corrupt_metadata(
            "Generation manifest", source, f"root must be a JSON object, got {type(data).__name__}"
        )

    keys = set(data.keys())
    missing = _MANIFEST_ALLOWED_KEYS - keys
    if missing:
        raise _corrupt_metadata("Generation manifest", source, f"missing keys: {sorted(missing)}")
    extra = keys - _MANIFEST_ALLOWED_KEYS
    if extra:
        raise _corrupt_metadata("Generation manifest", source, f"unexpected keys: {sorted(extra)}")

    schema_version = data["schema_version"]
    if not _is_strict_int(schema_version) or schema_version != 1:
        raise _corrupt_metadata(
            "Generation manifest", source, f"schema_version must be 1, got {schema_version!r}"
        )

    step_id = data["step_id"]
    if not isinstance(step_id, str) or not (1 <= len(step_id) <= 128) or not step_id.strip():
        raise _corrupt_metadata("Generation manifest", source, f"invalid step_id: {step_id!r}")

    try:
        attempt_id = validate_single_component(
            data["attempt_id"],
            label="manifest attempt_id",
            forbid_dot_prefix=True,
            forbidden_names=(HEAD_NAME,),
            max_length=128,
            category="concurrency",
        )
    except WorkspaceError as exc:
        raise _corrupt_metadata("Generation manifest", source, str(exc)) from exc

    writer_generation = data["writer_generation"]
    if not _is_strict_int(writer_generation) or not (1 <= writer_generation <= _MAX_SAFE_INT):
        raise _corrupt_metadata(
            "Generation manifest",
            source,
            f"writer_generation must be int >= 1: {writer_generation!r}",
        )

    raw_upstream = data["upstream_generation_ids"]
    if not isinstance(raw_upstream, dict) or len(raw_upstream) > 64:
        raise _corrupt_metadata(
            "Generation manifest", source, "upstream_generation_ids must be an object (<= 64)"
        )
    upstream: dict[str, str] = {}
    for k, v in raw_upstream.items():
        if (
            not isinstance(k, str)
            or not k.strip()
            or not isinstance(v, str)
            or not (1 <= len(v) <= 128)
            or not v.strip()
        ):
            raise _corrupt_metadata(
                "Generation manifest", source, f"invalid upstream_generation_ids entry {k!r}: {v!r}"
            )
        upstream[k] = v

    raw_files = data["files"]
    if not isinstance(raw_files, list) or len(raw_files) > 4096:
        raise _corrupt_metadata("Generation manifest", source, "files must be an array (<= 4096)")

    entries: list[ArtifactEntry] = []
    seen_paths: set[str] = set()
    for idx, item in enumerate(raw_files):
        if not isinstance(item, dict):
            raise _corrupt_metadata(
                "Generation manifest", source, f"files[{idx}] must be an object"
            )
        item_keys = set(item.keys())
        missing_item = _MANIFEST_ENTRY_REQUIRED_KEYS - item_keys
        if missing_item:
            raise _corrupt_metadata(
                "Generation manifest", source, f"files[{idx}] missing: {sorted(missing_item)}"
            )
        extra_item = item_keys - _MANIFEST_ENTRY_ALLOWED_KEYS
        if extra_item:
            raise _corrupt_metadata(
                "Generation manifest", source, f"files[{idx}] unexpected: {sorted(extra_item)}"
            )
        rel_path = item["relative_path"]
        if (
            not isinstance(rel_path, str)
            or not (1 <= len(rel_path) <= 512)
            or "\\" in rel_path
            or "\x00" in rel_path
            or _FROZEN_RELPATH_RE.fullmatch(rel_path) is None
        ):
            raise _corrupt_metadata(
                "Generation manifest", source, f"files[{idx}].relative_path invalid: {rel_path!r}"
            )
        try:
            normalized_rel = normalize_artifact_relpath(rel_path)
        except WorkspaceError as exc:
            raise _corrupt_metadata(
                "Generation manifest", source, f"files[{idx}].relative_path invalid: {exc}"
            ) from exc
        if normalized_rel in seen_paths:
            raise _corrupt_metadata(
                "Generation manifest", source, f"duplicate relative_path: {normalized_rel!r}"
            )
        seen_paths.add(normalized_rel)
        sha = item["sha256"]
        if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
            raise _corrupt_metadata(
                "Generation manifest", source, f"files[{idx}].sha256 invalid: {sha!r}"
            )
        size_bytes = item["size_bytes"]
        if not _is_strict_int(size_bytes) or not (0 <= size_bytes <= _MAX_SAFE_INT):
            raise _corrupt_metadata(
                "Generation manifest", source, f"files[{idx}].size_bytes invalid: {size_bytes!r}"
            )
        dev = item.get("dev", 0)
        if not _is_strict_int(dev) or dev < 0:
            raise _corrupt_metadata(
                "Generation manifest", source, f"files[{idx}].dev invalid: {dev!r}"
            )
        ino = item.get("ino", 0)
        if not _is_strict_int(ino) or ino < 0:
            raise _corrupt_metadata(
                "Generation manifest", source, f"files[{idx}].ino invalid: {ino!r}"
            )
        entries.append(
            ArtifactEntry(
                relative_path=rel_path,
                sha256=sha,
                size_bytes=size_bytes,
                dev=dev,
                ino=ino,
            )
        )

    return ArtifactManifest(
        schema_version=schema_version,
        step_id=step_id,
        attempt_id=attempt_id,
        writer_generation=writer_generation,
        upstream_generation_ids=upstream,
        files=tuple(entries),
        manifest_sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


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


def _verify_artifact_fd(
    gen_dir: Path,
    generation_id: str,
    entry: ArtifactEntry,
    *,
    collect_bytes: bool,
    require_sealed_inode: bool = False,
) -> tuple[Path, bytes]:
    """Open, ``fstat``, and stream-hash *entry* through ONE ``O_NOFOLLOW`` descriptor.

    Buffers file contents ONLY when ``collect_bytes=True`` (e.g., handshake ``rsp.json``);
    digest-only verification streams in constant memory (R11-11).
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
        if require_sealed_inode and (
            st.st_nlink != 1
            or (st.st_mode & 0o222) != 0
            or (st.st_dev, st.st_ino) != (entry.dev, entry.ino)
        ):
            raise WorkspaceError(
                "workspace.revision_conflict",
                f"Artifact '{entry.relative_path}' failed sealed-inode immutability check "
                f"(nlink={st.st_nlink}, mode={oct(stat.S_IMODE(st.st_mode))}) in "
                f"'{generation_id}'.",
                category="concurrency",
            )
        chunks: list[bytes] = []
        hasher = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, 1024 * 1024):
            total += len(chunk)
            if total > entry.size_bytes:
                break
            hasher.update(chunk)
            if collect_bytes:
                chunks.append(chunk)
    except OSError as exc:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Artifact '{entry.relative_path}' could not be read: {exc}",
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
    return target, (b"".join(chunks) if collect_bytes else b"")


def read_verified_artifact_bytes(
    gen_dir: Path,
    generation_id: str,
    entry: ArtifactEntry,
) -> tuple[Path, bytes]:
    """Open, read, and hash *entry* through ONE ``O_NOFOLLOW`` descriptor, returning verified
    bytes.
    """
    return _verify_artifact_fd(gen_dir, generation_id, entry, collect_bytes=True)


def verify_artifact_entry_file(
    gen_dir: Path,
    generation_id: str,
    entry: ArtifactEntry,
    *,
    require_sealed_inode: bool = False,
) -> Path:
    """Verify no symlinks, containment inside *gen_dir*, exact size, and SHA-256 in O(1) memory."""
    target, _ = _verify_artifact_fd(
        gen_dir,
        generation_id,
        entry,
        collect_bytes=False,
        require_sealed_inode=require_sealed_inode,
    )
    return target
