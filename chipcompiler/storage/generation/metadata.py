"""Stored generation head and compatibility exports of the shared manifest schema."""

from dataclasses import dataclass

from chipcompiler.data.artifacts.manifest import (
    _MAX_SAFE_INT,
    _SHA256_RE,
    ArtifactEntry,
    ArtifactManifest,
    _corrupt_metadata,
    _is_strict_int,
    _loads_json_strict,
    parse_manifest_bytes,
)

__all__ = [
    "ArtifactEntry",
    "ArtifactManifest",
    "GenerationHead",
    "_MAX_SAFE_INT",
    "_SHA256_RE",
    "_corrupt_metadata",
    "_is_strict_int",
    "_loads_json_strict",
    "parse_manifest_bytes",
]


@dataclass(frozen=True)
class GenerationHead:
    schema_version: int
    step_id: str
    active_generation_id: str
    writer_generation: int
    manifest_sha256: str
    updated_at: float
