"""CLI disclosures for the read-only workspace runtime projection."""

import shlex

from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.project.workspace_state import WorkspaceState


def runtime_summary(state: WorkspaceState, project_dir: str) -> dict:
    runtime = state.runtime
    fields = {
        "run_id": runtime.run_id,
        "pid": runtime.pid,
        "host_id": runtime.host_id,
        "orphan_reason": runtime.orphan_reason,
        "issue": runtime.issue,
        "can_reconcile": runtime.can_reconcile,
    }
    if runtime.can_reconcile:
        cmd = disclosure_cmd("ecc process reconcile", project_dir, state.workspace_id)
        if runtime.reconcile_mode == "registered" and runtime.reconcile_run_id:
            cmd += f" --run-id {shlex.quote(runtime.reconcile_run_id)}"
        fields["reconcile_cmd"] = cmd
    return {key: value for key, value in fields.items() if value is not None}


def runtime_fields(state: WorkspaceState, project_dir: str) -> dict:
    """Flat list/status fields disclose the host only for remote registrations."""
    if state.run_state == "idle":
        return {}
    fields = runtime_summary(state, project_dir)
    del fields["can_reconcile"]
    if state.run_state != "running_remote":
        fields.pop("host_id", None)
    if "issue" in fields:
        fields["runtime_issue"] = fields.pop("issue")
    return fields
