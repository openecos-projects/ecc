"""Lower-layer read-only Generation verification, schema validation, lock & safe staging helpers.

Lives in ``chipcompiler.data`` with ZERO imports from ``chipcompiler.engine``, ``cli``,
``project``, or ``analysis`` so data-layer persistence (``results.py``, ``ledger.py``,
``handshake/files.py``) and engine-layer storage (``engine/storage/generations.py``) share one
authoritative implementation of:
- Single-component generation/attempt identifier validation
- Cross-process store locking with root/symlink validation BEFORE lock open
- Strict ``artifact-manifest.v1.schema.json`` parsing & verification
- Read-only Head + manifest + artifact checksum verification
- Directory-descriptor (``dir_fd`` + ``O_NOFOLLOW``) safe staging mutations
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.model import WorkspaceError

MANIFEST_NAME = "artifact-manifest.v1.json"
HEAD_NAME = "head.json"
STORE_LOCK_NAME = ".store.lock"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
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

_THREAD_FLOCK_DEPTH = threading.local()


def _is_strict_int(value: object) -> bool:
    return type(value) is int


def validate_single_component(
    value: object,
    *,
    label: str = "identifier",
    forbid_dot_prefix: bool = False,
    forbidden_names: Sequence[str] = (),
    max_length: int = 128,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "auth_security",
) -> str:
    """Require *value* to be a single safe path component with no traversal or separators."""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > max_length
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or value in {".", ".."}
        or Path(value).name != value
        or (forbid_dot_prefix and value.startswith("."))
        or value in forbidden_names
    ):
        raise error_cls(
            "artifact.path_traversal",
            f"Invalid {label}: expected a single safe path component, got {value!r}",
            category=category,
        )
    return value


def normalize_artifact_relpath(relative_path: str) -> str:
    """Normalize a relative artifact path while preserving dot-prefixed filenames (R8-05)."""
    if not isinstance(relative_path, str) or "\x00" in relative_path:
        raise WorkspaceError(
            "artifact.path_traversal",
            f"Artifact path must be a valid relative string: {relative_path!r}",
            category="auth_security",
        )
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


def ensure_no_symlink_components(
    root: Path,
    rel_posix: str,
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
    category: str = "auth_security",
) -> Path:
    """Reject symlinks on *root* or any intermediate/leaf component along *rel_posix*."""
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


def sha256_file(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def generation_store_lock(
    generations_root: Path | None,
    *,
    create: bool = True,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> Iterator[None]:
    """Reentrant-safe cross-process POSIX flock validating root & lock target BEFORE opening.

    Always acquires the store lock as the OUTERMOST generation lock (before any in-process
    ``ReaderPinRegistry._lock``) to eliminate circular lock-order inversion (F01 / F07).
    """
    if generations_root is None:
        yield
        return
    if generations_root.is_symlink():
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Generations root is a symlink: {generations_root}",
            category="contract",
        )
    if generations_root.exists() and not generations_root.is_dir():
        raise error_cls(
            "artifact.corrupt_or_stale",
            f"Generations root is not a directory: {generations_root}",
            category="concurrency",
        )
    if not generations_root.exists():
        if not create:
            yield
            return
        generations_root.mkdir(parents=True, exist_ok=True)
    if generations_root.is_symlink():
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Generations root is a symlink: {generations_root}",
            category="contract",
        )
    lock_file = generations_root / STORE_LOCK_NAME
    if lock_file.is_symlink():
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Generation store lock is a symlink: {lock_file}",
            category="contract",
        )
    lock_path = lock_file.resolve()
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
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_file), flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise error_cls(
                "artifact.symlink_forbidden",
                f"Generation store lock is a symlink: {lock_file}",
                category="contract",
            ) from exc
        raise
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
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Generation manifest '{manifest_path}' could not be read: {exc}",
                category="concurrency",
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


def _corrupt_manifest(source: str, detail: str) -> WorkspaceError:
    return WorkspaceError(
        "artifact.corrupt_or_stale",
        f"Generation manifest '{source}' is corrupt: {detail}",
        category="concurrency",
    )


def parse_manifest_bytes(raw_bytes: bytes, *, source: str = MANIFEST_NAME) -> ArtifactManifest:
    """Strictly parse and validate *raw_bytes* against ``artifact-manifest.v1.schema.json``."""
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _corrupt_manifest(source, f"invalid UTF-8 JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise _corrupt_manifest(source, f"root must be a JSON object, got {type(data).__name__}")

    keys = set(data.keys())
    missing = _MANIFEST_ALLOWED_KEYS - keys
    if missing:
        raise _corrupt_manifest(source, f"missing required keys: {sorted(missing)}")
    extra = keys - _MANIFEST_ALLOWED_KEYS
    if extra:
        raise _corrupt_manifest(source, f"unexpected keys: {sorted(extra)}")

    schema_version = data["schema_version"]
    if not _is_strict_int(schema_version) or schema_version != 1:
        raise _corrupt_manifest(source, f"schema_version must be 1, got {schema_version!r}")

    step_id = data["step_id"]
    if not isinstance(step_id, str) or not (1 <= len(step_id) <= 128) or not step_id.strip():
        raise _corrupt_manifest(source, f"invalid step_id: {step_id!r}")

    raw_attempt_id = data["attempt_id"]
    try:
        attempt_id = validate_single_component(
            raw_attempt_id,
            label="manifest attempt_id",
            forbid_dot_prefix=True,
            forbidden_names=(HEAD_NAME,),
            max_length=128,
            category="concurrency",
        )
    except WorkspaceError as exc:
        raise _corrupt_manifest(source, str(exc)) from exc

    writer_generation = data["writer_generation"]
    if not _is_strict_int(writer_generation) or writer_generation < 1:
        raise _corrupt_manifest(
            source, f"writer_generation must be int >= 1: {writer_generation!r}"
        )

    raw_upstream = data["upstream_generation_ids"]
    if not isinstance(raw_upstream, dict) or len(raw_upstream) > 64:
        raise _corrupt_manifest(source, "upstream_generation_ids must be an object (<= 64 entries)")
    upstream: dict[str, str] = {}
    for k, v in raw_upstream.items():
        if (
            not isinstance(k, str)
            or not k.strip()
            or not isinstance(v, str)
            or not (1 <= len(v) <= 128)
            or not v.strip()
        ):
            raise _corrupt_manifest(source, f"invalid upstream_generation_ids entry {k!r}: {v!r}")
        upstream[k] = v

    raw_files = data["files"]
    if not isinstance(raw_files, list) or len(raw_files) > 4096:
        raise _corrupt_manifest(source, "files must be an array (<= 4096 items)")

    entries: list[ArtifactEntry] = []
    for idx, item in enumerate(raw_files):
        if not isinstance(item, dict):
            raise _corrupt_manifest(source, f"files[{idx}] must be an object")
        item_keys = set(item.keys())
        missing_item = _MANIFEST_ENTRY_REQUIRED_KEYS - item_keys
        if missing_item:
            raise _corrupt_manifest(
                source, f"files[{idx}] missing required keys: {sorted(missing_item)}"
            )
        extra_item = item_keys - _MANIFEST_ENTRY_ALLOWED_KEYS
        if extra_item:
            raise _corrupt_manifest(
                source, f"files[{idx}] has unexpected keys: {sorted(extra_item)}"
            )
        rel_path = item["relative_path"]
        if (
            not isinstance(rel_path, str)
            or not (1 <= len(rel_path) <= 512)
            or rel_path.startswith("/")
            or "\x00" in rel_path
        ):
            raise _corrupt_manifest(source, f"files[{idx}].relative_path invalid: {rel_path!r}")
        try:
            normalize_artifact_relpath(rel_path)
        except WorkspaceError as exc:
            raise _corrupt_manifest(source, f"files[{idx}].relative_path invalid: {exc}") from exc
        sha = item["sha256"]
        if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
            raise _corrupt_manifest(source, f"files[{idx}].sha256 invalid: {sha!r}")
        size_bytes = item["size_bytes"]
        if not _is_strict_int(size_bytes) or size_bytes < 0:
            raise _corrupt_manifest(source, f"files[{idx}].size_bytes invalid: {size_bytes!r}")
        dev = item.get("dev", 0)
        if not _is_strict_int(dev) or dev < 0:
            raise _corrupt_manifest(source, f"files[{idx}].dev invalid: {dev!r}")
        ino = item.get("ino", 0)
        if not _is_strict_int(ino) or ino < 0:
            raise _corrupt_manifest(source, f"files[{idx}].ino invalid: {ino!r}")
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

    Returns ``None`` ONLY when ``head.json`` does not exist and ``.generations`` is not a symlink.
    Raises ``WorkspaceError`` on any symlink, unreadable file, malformed JSON, invalid field, or
    ``expected_step_id`` mismatch.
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
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Generation head '{head_path}' is not a regular file.",
            category="concurrency",
        )
    try:
        data = json.loads(head_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Generation head '{head_path}' is corrupt or unreadable: {exc}",
            category="concurrency",
        ) from exc
    if not isinstance(data, dict):
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Generation head '{head_path}' must be a JSON object.",
            category="concurrency",
        )
    raw_sv = data.get("schema_version", 1)
    if not _is_strict_int(raw_sv) or raw_sv != 1:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Generation head '{head_path}' has invalid schema_version: {raw_sv!r}",
            category="concurrency",
        )
    raw_active_id = data.get("active_generation_id")
    try:
        active_id = validate_single_component(
            raw_active_id,
            label="head active_generation_id",
            forbid_dot_prefix=True,
            forbidden_names=(HEAD_NAME,),
            max_length=128,
            category="concurrency",
        )
    except WorkspaceError as exc:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Generation head '{head_path}' has invalid active_generation_id: {exc}",
            category="concurrency",
        ) from exc
    raw_step_id = data.get("step_id")
    if not isinstance(raw_step_id, str) or not raw_step_id.strip():
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Generation head '{head_path}' is missing a valid step_id.",
            category="concurrency",
        )
    step_id = raw_step_id.strip()
    if expected_step_id is not None and expected_step_id != "step" and step_id != expected_step_id:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Head step_id '{step_id}' != expected step '{expected_step_id}'.",
            category="concurrency",
        )
    raw_manifest_sha = data.get("manifest_sha256")
    if (
        not isinstance(raw_manifest_sha, str)
        or _SHA256_RE.fullmatch(raw_manifest_sha.strip()) is None
    ):
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Generation head '{head_path}' is missing a valid sha256 manifest_sha256.",
            category="concurrency",
        )
    raw_writer_gen = data.get("writer_generation", 1)
    if not _is_strict_int(raw_writer_gen) or raw_writer_gen < 1:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Generation head '{head_path}' has invalid writer_generation: {raw_writer_gen!r}",
            category="concurrency",
        )
    raw_updated = data.get("updated_at", 0.0)
    if (
        isinstance(raw_updated, bool)
        or not isinstance(raw_updated, (int, float))
        or not math.isfinite(float(raw_updated))
    ):
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Generation head '{head_path}' has invalid updated_at: {raw_updated!r}",
            category="concurrency",
        )
    return GenerationHead(
        schema_version=raw_sv,
        step_id=step_id,
        active_generation_id=active_id,
        writer_generation=raw_writer_gen,
        manifest_sha256=raw_manifest_sha.strip(),
        updated_at=float(raw_updated),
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
    """Verify that *head*'s generation directory & manifest match *head* and the frozen schema."""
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
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            (f"Manifest attempt_id '{manifest.attempt_id}' != head '{head.active_generation_id}'."),
            category="concurrency",
        )
    if not head.step_id or manifest.step_id != head.step_id:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Manifest step_id '{manifest.step_id}' != head '{head.step_id}'.",
            category="concurrency",
        )
    if (
        expected_step_id is not None
        and expected_step_id != "step"
        and head.step_id != expected_step_id
    ):
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Head step_id '{head.step_id}' != expected step '{expected_step_id}'.",
            category="concurrency",
        )
    if not head.manifest_sha256 or manifest.manifest_sha256 != head.manifest_sha256:
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Manifest digest mismatch for generation '{head.active_generation_id}'.",
            category="concurrency",
        )
    return gen_dir, manifest


def verify_artifact_entry_file(gen_dir: Path, generation_id: str, entry: ArtifactEntry) -> Path:
    """Verify no symlinks, containment inside *gen_dir*, exact size, and SHA-256 digest."""
    normalized = normalize_artifact_relpath(entry.relative_path)
    raw_target = ensure_no_symlink_components(gen_dir, normalized)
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
        actual_sha = sha256_file(target)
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


def _open_staging_parent_dir_fd(
    staging_dir: Path,
    parent_parts: Sequence[str],
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> int:
    """Walk/create every directory under *staging_dir* using ``dir_fd`` + ``O_NOFOLLOW``."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if staging_dir.is_symlink():
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Staging directory is a symlink: {staging_dir}",
            category="contract",
        )
    try:
        cur_fd = os.open(str(staging_dir), dir_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise error_cls(
                "artifact.symlink_forbidden",
                f"Staging directory is not a real directory: {staging_dir}",
                category="contract",
            ) from exc
        raise

    try:
        for part in parent_parts:
            safe_part = validate_single_component(
                part,
                label="staged directory component",
                error_cls=error_cls,
                category="contract",
            )
            try:
                next_fd = os.open(safe_part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                with suppress(FileExistsError):
                    os.mkdir(safe_part, 0o755, dir_fd=cur_fd)
                try:
                    next_fd = os.open(safe_part, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise error_cls(
                            "artifact.symlink_forbidden",
                            f"Staged parent component is a symlink or non-directory: {safe_part}",
                            category="contract",
                        ) from exc
                    raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise error_cls(
                        "artifact.symlink_forbidden",
                        f"Staged parent component is a symlink or non-directory: {safe_part}",
                        category="contract",
                    ) from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def _check_existing_leaf_in_dir_fd(
    parent_fd: int,
    leaf: str,
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    try:
        st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise error_cls(
            "artifact.symlink_forbidden",
            f"Staged target is a symlink: {leaf}",
            category="contract",
        )
    if not stat.S_ISREG(st.st_mode):
        raise error_cls(
            "artifact.unsupported_file_type",
            f"Staged target is not a regular file: {leaf}",
            category="contract",
        )
    if st.st_nlink > 1:
        raise error_cls(
            "artifact.shared_inode_forbidden",
            f"Staged target shares a mutable hardlink (nlink={st.st_nlink}): {leaf}",
            category="contract",
        )


def write_staged_bytes_nofollow(
    staging_dir: Path,
    relative_parts: Sequence[str],
    raw_bytes: bytes,
    *,
    mode: int = 0o644,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    """Write *raw_bytes* into *staging_dir* using ``dir_fd`` + ``O_NOFOLLOW`` + exclusive temp."""
    if not relative_parts:
        raise error_cls(
            "artifact.path_traversal",
            "Staged target relative path must not be empty.",
            category="contract",
        )
    leaf = validate_single_component(
        relative_parts[-1],
        label="staged filename",
        error_cls=error_cls,
        category="contract",
    )
    parent_fd = _open_staging_parent_dir_fd(staging_dir, relative_parts[:-1], error_cls=error_cls)
    tmp_name = f".{leaf}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        wfd = os.open(tmp_name, flags, mode, dir_fd=parent_fd)
        try:
            view = memoryview(raw_bytes)
            written = 0
            while written < len(raw_bytes):
                n = os.write(wfd, view[written:])
                if n <= 0:
                    raise OSError("short write while staging artifact")
                written += n
            os.fchmod(wfd, mode)
            os.fsync(wfd)
            dst_st = os.fstat(wfd)
            if dst_st.st_nlink != 1:
                raise error_cls(
                    "artifact.shared_inode_forbidden",
                    f"Staged artifact shares mutable inode: {leaf}",
                    category="contract",
                )
        except Exception:
            os.close(wfd)
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=parent_fd)
            raise
        os.close(wfd)
        _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
        os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def copy_file_to_staging_nofollow(
    staging_dir: Path,
    relative_parts: Sequence[str],
    src_file: Path,
    *,
    mode: int = 0o444,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    """Copy *src_file* into *staging_dir* with strict parent/leaf ``O_NOFOLLOW`` isolation (F01)."""
    if not relative_parts:
        raise error_cls(
            "artifact.path_traversal",
            "Staged target relative path must not be empty.",
            category="contract",
        )
    leaf = validate_single_component(
        relative_parts[-1],
        label="staged filename",
        error_cls=error_cls,
        category="contract",
    )
    parent_fd = _open_staging_parent_dir_fd(staging_dir, relative_parts[:-1], error_cls=error_cls)
    tmp_name = f".{leaf}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
        src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            rfd = os.open(str(src_file), src_flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise error_cls(
                    "artifact.symlink_forbidden",
                    f"Source file is a symlink: {src_file}",
                    category="contract",
                ) from exc
            raise
        try:
            src_st = os.fstat(rfd)
            if not stat.S_ISREG(src_st.st_mode):
                raise error_cls(
                    "artifact.unsupported_file_type",
                    f"Source artifact is not a regular file: {src_file}",
                    category="contract",
                )
            wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            wfd = os.open(tmp_name, wflags, 0o600, dir_fd=parent_fd)
            try:
                while chunk := os.read(rfd, 1024 * 1024):
                    view = memoryview(chunk)
                    written = 0
                    while written < len(chunk):
                        n = os.write(wfd, view[written:])
                        if n <= 0:
                            raise OSError("short write while staging artifact copy")
                        written += n
                os.fchmod(wfd, mode)
                os.fsync(wfd)
                dst_st = os.fstat(wfd)
                if dst_st.st_ino == src_st.st_ino or dst_st.st_nlink != 1:
                    raise error_cls(
                        "artifact.shared_inode_forbidden",
                        f"Staged output shares mutable inode: {leaf}",
                        category="contract",
                    )
            except Exception:
                os.close(wfd)
                with suppress(OSError):
                    os.unlink(tmp_name, dir_fd=parent_fd)
                raise
            os.close(wfd)
        finally:
            os.close(rfd)
        _check_existing_leaf_in_dir_fd(parent_fd, leaf, error_cls=error_cls)
        os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)
