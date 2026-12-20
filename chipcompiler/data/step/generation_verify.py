"""Compatibility alias for ``chipcompiler.storage.generation.verify``."""

import sys

from chipcompiler.storage.generation import verify as _canonical
from chipcompiler.storage.generation.verify import (
    HEAD_NAME,
    MANIFEST_NAME,
    STORE_LOCK_NAME,
    ArtifactEntry,
    ArtifactManifest,
    GenerationHead,
    checked_generation_dir,
    copy_file_to_staging_nofollow,
    ensure_no_symlink_components,
    ensure_subdir_nofollow,
    generation_store_lock,
    normalize_artifact_relpath,
    open_dir_nofollow,
    os,
    parse_manifest_bytes,
    read_generation_head,
    read_verified_artifact_bytes,
    sha256_file,
    validate_single_component,
    verify_artifact_entry_file,
    verify_generation_head_and_manifest,
    write_staged_bytes_nofollow,
)

__all__ = [
    "ArtifactEntry",
    "ArtifactManifest",
    "GenerationHead",
    "HEAD_NAME",
    "MANIFEST_NAME",
    "STORE_LOCK_NAME",
    "checked_generation_dir",
    "copy_file_to_staging_nofollow",
    "ensure_no_symlink_components",
    "ensure_subdir_nofollow",
    "generation_store_lock",
    "normalize_artifact_relpath",
    "open_dir_nofollow",
    "os",
    "parse_manifest_bytes",
    "read_generation_head",
    "read_verified_artifact_bytes",
    "sha256_file",
    "validate_single_component",
    "verify_artifact_entry_file",
    "verify_generation_head_and_manifest",
    "write_staged_bytes_nofollow",
]

sys.modules[__name__] = _canonical
