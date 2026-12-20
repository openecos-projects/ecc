"""Compatibility alias for ``chipcompiler.project.records.manifest``."""

import sys

from chipcompiler.project.records import manifest as _canonical
from chipcompiler.project.records.manifest import (
    _WORKSPACE_STATUSES,
    CONFIG_FILENAME,
    MANIFEST_FILENAME,
    PRESET_MANIFEST_RANGE,
    ManifestError,
    ManifestWorkspace,
    ProjectManifest,
    _flow_position,
    _manifest_frequency,
    _normalize_manifest_document,
    _normalize_workspace_entry,
    _optional_str,
    _record,
    _slugify,
    _validate_mpc,
    _workspace_skip_steps,
    assemble_config,
    base_design_from_config,
    classify_project,
    find_manifest,
    has_legacy_runs_layout,
    is_manifest_flow_step,
    load_manifest,
    load_manifest_in_dir,
    validate_manifest_mpc,
    validate_manifest_range,
)

__all__ = [
    "CONFIG_FILENAME",
    "MANIFEST_FILENAME",
    "ManifestError",
    "ManifestWorkspace",
    "PRESET_MANIFEST_RANGE",
    "ProjectManifest",
    "_WORKSPACE_STATUSES",
    "_flow_position",
    "_manifest_frequency",
    "_normalize_manifest_document",
    "_normalize_workspace_entry",
    "_optional_str",
    "_record",
    "_slugify",
    "_validate_mpc",
    "_workspace_skip_steps",
    "assemble_config",
    "base_design_from_config",
    "classify_project",
    "find_manifest",
    "has_legacy_runs_layout",
    "is_manifest_flow_step",
    "load_manifest",
    "load_manifest_in_dir",
    "validate_manifest_mpc",
    "validate_manifest_range",
]

sys.modules[__name__] = _canonical
