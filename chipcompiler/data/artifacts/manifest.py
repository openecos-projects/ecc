"""Frozen generation manifest schema, value types and strict metadata decoding."""

import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.utility.directory import validate_single_component

MANIFEST_NAME = "artifact-manifest.v1.json"
HEAD_NAME = "head.json"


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
    def from_bytes(cls, raw_bytes: bytes, *, source: str = MANIFEST_NAME) -> "ArtifactManifest":
        return parse_manifest_bytes(raw_bytes, source=source)

    @classmethod
    def from_file(cls, manifest_path: Path) -> "ArtifactManifest":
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
            error_cls=WorkspaceError,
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
