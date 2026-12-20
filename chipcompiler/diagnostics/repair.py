"""Compatibility exports for the original Python API."""

from chipcompiler.compat.diagnostics import (
    CommandContext,
    CommandResult,
    ProjectDoctorInput,
    ProjectReconcileInput,
    WorkspaceCheckInput,
    WorkspaceRefreshInput,
    _execute,
    _plan,
    aggregate,
    apply_workspace_parameters,
    project_doctor,
    project_reconcile,
    read_engineering_snapshot_from_directory,
    refresh_workspace,
    repair,
    workspace_context,
    workspace_fork,
)
from chipcompiler.data.flow.status import get_run_status, read_flow_json
from chipcompiler.data.parameter_schema import validate_schema_type
from chipcompiler.data.step_parameters import is_step_scoped, parse_step_key, step_key
from chipcompiler.data.workspace.config_manifest import modified_derived_configs
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.names import invalid_workspace_name
from chipcompiler.diagnostics.core.model import diagnostic_fingerprint
from chipcompiler.diagnostics.workflows.aggregate import project_diagnosis
from chipcompiler.diagnostics.workflows.repair import PROJECT, TIERS, Plan, _parameters
from chipcompiler.params import validate_value, workspace_param_step, workspace_param_value
from chipcompiler.project.config import resolve_pdk_root
from chipcompiler.project.records.import_journal import read_without_recovery
from chipcompiler.project.records.locking import manifest_lock
from chipcompiler.project.records.manifest import base_design_from_config, load_manifest
from chipcompiler.project.runtime_processes import identity_is_live
from chipcompiler.storage.workspace import load_workspace
from chipcompiler.utility import file_digest
from chipcompiler.utility.workspace_lock import owns_workspace_lock, workspace_lock

__all__ = [
    "CommandContext",
    "CommandResult",
    "PROJECT",
    "Plan",
    "ProjectDoctorInput",
    "ProjectReconcileInput",
    "TIERS",
    "Workspace",
    "WorkspaceCheckInput",
    "WorkspaceRefreshInput",
    "_execute",
    "_parameters",
    "_plan",
    "aggregate",
    "apply_workspace_parameters",
    "base_design_from_config",
    "diagnostic_fingerprint",
    "file_digest",
    "get_run_status",
    "identity_is_live",
    "invalid_workspace_name",
    "is_step_scoped",
    "load_manifest",
    "load_workspace",
    "manifest_lock",
    "modified_derived_configs",
    "owns_workspace_lock",
    "parse_step_key",
    "project_diagnosis",
    "project_doctor",
    "project_reconcile",
    "read_engineering_snapshot_from_directory",
    "read_flow_json",
    "read_without_recovery",
    "refresh_workspace",
    "repair",
    "resolve_pdk_root",
    "step_key",
    "validate_schema_type",
    "validate_value",
    "workspace_context",
    "workspace_fork",
    "workspace_lock",
    "workspace_param_step",
    "workspace_param_value",
]
