"""Project one read-only workspace state from a manifest registration and its flow ledger."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from chipcompiler.project import runtime_processes as runtime
from chipcompiler.project.ledger import (
    DEFAULT_MAX_FLOW_BYTES as DEFAULT_MAX_FLOW_BYTES,
)
from chipcompiler.project.ledger import (
    FlowLedgerReadResult,
    LedgerAvailability,
    effective_step_state,
    read_workspace_flow_ledger,
)
from chipcompiler.project.ledger import (
    compute_flow_run_status as compute_flow_run_status,
)
from chipcompiler.project.ledger import (
    is_advisory_step as is_advisory_step,
)
from chipcompiler.project.manifest import ManifestWorkspace, ProjectManifest

RunState = Literal["idle", "running", "running_remote", "orphaned", "invalid_runtime"]
FlowState = Literal[
    "not_started", "in_progress", "ongoing", "success", "failed", "missing", "corrupt"
]
WorkspaceSummaryStatus = Literal["archived", "running", "orphaned", FlowState]
OrphanReason = Literal["stale_local_process", "unregistered_ongoing_flow"]
ReconcileMode = Literal["registered", "unregistered"]
LiveCheck = Callable[[dict[str, Any]], bool]


@dataclass(frozen=True)
class FlowLedgerState:
    flow_state: FlowState
    availability: LedgerAvailability
    raw_run_status: str | None
    directory_exists: bool
    steps_total: int = 0
    steps_completed: int = 0
    active_steps: tuple[str, ...] = ()
    ongoing_steps: tuple[str, ...] = ()
    pending_steps: tuple[str, ...] = ()
    failed_steps: tuple[str, ...] = ()
    start_step: str | None = None
    end_step: str | None = None
    has_recoverable_ongoing: bool = False
    ongoing_run_id: str | None = None
    strict_valid: bool = True


@dataclass(frozen=True)
class RuntimeProcessState:
    run_state: RunState
    run_id: str | None = None
    pid: int | None = None
    host_id: str | None = None
    started_at: float | None = None
    log_path: str | None = None
    orphan_reason: OrphanReason | None = None
    issue: str | None = None
    can_reconcile: bool = False
    reconcile_mode: ReconcileMode | None = None
    reconcile_run_id: str | None = None

    @property
    def is_live_local(self) -> bool:
        return self.run_state == "running"

    @property
    def needs_attention(self) -> bool:
        return self.run_state in {"orphaned", "invalid_runtime"}


@dataclass(frozen=True)
class WorkspaceState:
    workspace_id: str
    workspace_path: str
    archived: bool
    run_state: RunState
    flow_state: FlowState
    status: WorkspaceSummaryStatus
    runtime: RuntimeProcessState
    flow: FlowLedgerState


_FLOW_STATES: dict[str, FlowState] = {
    "unstart": "not_started",
    "partial": "in_progress",
    "ongoing": "ongoing",
    "success": "success",
    "failed": "failed",
}


def _flow_state(ledger: FlowLedgerReadResult) -> FlowLedgerState:
    state: FlowState = "missing" if ledger.availability == "missing" else "corrupt"
    if ledger.strict_valid and ledger.raw_flow_status is not None:
        state = _FLOW_STATES[ledger.raw_flow_status]
    steps = ledger.steps
    statuses = [(s["name"], effective_step_state(s)) for s in steps]
    return FlowLedgerState(
        flow_state=state,
        availability=ledger.availability,
        raw_run_status=ledger.raw_flow_status,
        directory_exists=ledger.directory_exists,
        strict_valid=ledger.strict_valid,
        steps_total=len(steps),
        steps_completed=sum(s == "success" for _, s in statuses),
        active_steps=tuple(n for n, s in statuses if s in {"ongoing", "pending"}),
        ongoing_steps=tuple(n for n, s in statuses if s == "ongoing"),
        pending_steps=tuple(n for n, s in statuses if s == "pending"),
        failed_steps=tuple(n for n, s in statuses if s in {"incomplete", "invalid"}),
        start_step=steps[0]["name"] if steps else None,
        end_step=steps[-1]["name"] if steps else None,
        has_recoverable_ongoing=ledger.has_recoverable_ongoing,
        ongoing_run_id=ledger.ongoing_run_id,
    )


def _registered_process(
    manifest: ProjectManifest,
    entry: ManifestWorkspace,
    raw: Any,
    local_host: str | None,
    live_check: LiveCheck | None,
) -> RuntimeProcessState:
    if not isinstance(raw, dict):
        return RuntimeProcessState("invalid_runtime", issue="runtime process entry is not a record")
    pid = raw.get("pid")
    if type(pid) is not int or pid <= 0:
        pid = None
    run_id = None
    try:
        # normalize_run_id generates an ID for empty input on the write path.
        candidate = raw.get("run_id")
        if not isinstance(candidate, str) or not candidate:
            raise ValueError("run ID must be a non-empty canonical UUID")
        run_id = runtime.normalize_run_id(candidate)
        validated = runtime.validate_runtime_entry(raw)
        project = Path(manifest.project_dir)
        path = validated["workspace_path"]
        if path != runtime._registered_workspace_path(project, Path(entry.workspace_path)):
            raise ValueError("Runtime Workspace path does not match")
    except (TypeError, ValueError, OSError, RuntimeError) as exc:
        return RuntimeProcessState("invalid_runtime", run_id=run_id, pid=pid, issue=str(exc))

    process = RuntimeProcessState(
        "running_remote",
        run_id=run_id,
        pid=pid,
        host_id=validated["host_id"],
        started_at=validated["started_at"],
        log_path=validated["log_path"],
    )
    try:
        if process.host_id != (runtime.host_id() if local_host is None else local_host):
            return process
        if (live_check or runtime.identity_is_live)(validated):
            return replace(process, run_state="running")
    except Exception as exc:
        # Failed identity probes are not evidence of death.
        return replace(process, issue=str(exc))
    return replace(process, run_state="orphaned", orphan_reason="stale_local_process")


def inspect_runtime_process_state(
    manifest: ProjectManifest | None,
    entry: ManifestWorkspace,
    *,
    flow: FlowLedgerReadResult | None = None,
    local_host: str | None = None,
    live_check: LiveCheck | None = None,
) -> RuntimeProcessState:
    """Isolate bad registrations to one row. Attention alone never authorizes recovery."""
    if manifest is None:
        return RuntimeProcessState("idle")
    processes = manifest.raw.get("runtime_processes", {})
    if not isinstance(processes, dict):
        return RuntimeProcessState("invalid_runtime", issue="runtime_processes registry is invalid")
    key = entry.workspace_id
    if key in processes:
        process = _registered_process(manifest, entry, processes[key], local_host, live_check)
    elif flow and flow.strict_valid and flow.has_recoverable_ongoing:
        process = RuntimeProcessState(
            "orphaned", run_id=flow.ongoing_run_id, orphan_reason="unregistered_ongoing_flow"
        )
    else:
        return RuntimeProcessState("idle")

    if (
        process.run_state != "orphaned"
        or flow is None
        or not flow.directory_exists
        or key.startswith("-")
    ):
        return process
    valid = flow.availability == "available" and flow.strict_valid
    if process.orphan_reason == "stale_local_process":
        if not (valid or flow.availability == "missing"):
            return process
        return replace(
            process,
            can_reconcile=True,
            reconcile_mode="registered",
            reconcile_run_id=process.run_id,
        )
    return replace(process, can_reconcile=True, reconcile_mode="unregistered") if valid else process


def project_workspace_state(
    manifest: ProjectManifest | None,
    entry: ManifestWorkspace,
    *,
    ledger: FlowLedgerReadResult | None = None,
    local_host: str | None = None,
    live_check: LiveCheck | None = None,
) -> WorkspaceState:
    """Project a single workspace, reusing even missing or invalid reads supplied by callers."""
    if ledger is None:
        ledger = read_workspace_flow_ledger(entry.workspace_path)
    flow = _flow_state(ledger)
    runtime = inspect_runtime_process_state(
        manifest, entry, flow=ledger, local_host=local_host, live_check=live_check
    )
    archived = entry.status == "archived"
    status: WorkspaceSummaryStatus = flow.flow_state
    if archived:
        status = "archived"
    elif runtime.run_state in {"running", "running_remote"}:
        status = "running"
    elif runtime.needs_attention:
        status = "orphaned"
    return WorkspaceState(
        workspace_id=entry.workspace_id,
        workspace_path=entry.workspace_path,
        archived=archived,
        run_state=runtime.run_state,
        flow_state=flow.flow_state,
        status=status,
        runtime=runtime,
        flow=flow,
    )
