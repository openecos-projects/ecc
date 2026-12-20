"""Compatibility exports for the original Python API."""

from chipcompiler.compat.diagnostics import (
    CommandContext,
    WorkspaceCreateInput,
    WorkspaceForkInput,
    _create,
    _fork,
    preview,
    readiness,
    validate_effective,
)
from chipcompiler.data.flow.policy import is_skipped_record
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.names import invalid_workspace_name
from chipcompiler.data.workspace.range import bounded_indices, validate_entry_outputs
from chipcompiler.diagnostics.core.findings import Checks, finding
from chipcompiler.diagnostics.workflows.preflight import project_config
from chipcompiler.diagnostics.workflows.preview import _target
from chipcompiler.params import parse_cli_overrides
from chipcompiler.project.flow.selection import cli_step_policy, project_flow_plan
from chipcompiler.project.records.manifest import load_manifest
from chipcompiler.storage.workspace import load_workspace

__all__ = [
    "Checks",
    "CommandContext",
    "WorkspaceCreateInput",
    "WorkspaceForkInput",
    "WorkspaceLifecycleError",
    "_create",
    "_fork",
    "_target",
    "bounded_indices",
    "cli_step_policy",
    "finding",
    "invalid_workspace_name",
    "is_skipped_record",
    "load_manifest",
    "load_workspace",
    "parse_cli_overrides",
    "preview",
    "project_config",
    "project_flow_plan",
    "readiness",
    "validate_effective",
    "validate_entry_outputs",
]
