"""Separate requested-run outcome from full-flow delivery and quality gates."""

from chipcompiler.data.flow.definition import StateEnum
from chipcompiler.data.flow.insertion import inserted_step_kind
from chipcompiler.data.flow.topology import FLOW_TOPOLOGY_SCHEMA_VERSION
from chipcompiler.diagnostics.core.pressure import classify_kill_oom

from .files import MIB
from .reader import Workspace, identifier, mapping, step_identifier

_CANCELLED = {"cancelled", "canceled", "user_cancelled", "interrupted"}
_RESOURCES = {
    "oom",
    "oom_killed",
    "out_of_memory",
    "resource_error",
    "resource_exhausted",
    "resource_limit",
    "resource_stopped",
    "timeout",
    "disk_full",
}
# ECC emits these reasons under generic tool_crash / tool_error failure kinds.
_RESOURCE_CODES = {
    "resource.oom_killed",
    "resource.out_of_memory",
    "resource.host_protection",
    "resource.job_timeout",
    "resource.wall_timeout",
    "resource.startup_timeout",
    "resource.step_timeout",
}
_CANCEL_CODES = {"operation.cancelled", "worker.interrupted"}


def _selection(names: list[str], meta: dict, start: object, end: object) -> list[str]:
    if "only" in meta:
        only = meta["only"]
        if only not in names or "from_step" in meta or "through_step" in meta:
            return []
        return [only]
    if "from_step" in meta and names:
        start, end = meta["from_step"], names[-1]
    end = meta.get("through_step", end)
    if (
        not isinstance(start, str)
        or not isinstance(end, str)
        or start not in names
        or end not in names
    ):
        return []
    stop = names.index(end) + 1
    # A --to anchor includes its inserted checks. --only never expands.
    while "through_step" in meta and stop < len(names) and inserted_step_kind(names[stop]):
        stop += 1
    return names[names.index(start) : stop]


def _wave_order(ws: Workspace, selected: list[str], requested: list[str]) -> bool:
    """Accept reordered peers only when the frozen graph confirms a parallel wave."""
    if selected == requested:
        return True
    topology = mapping(ws.flow.get("topology"))
    version = topology.get("schema_version")
    if type(version) is not int or version != FLOW_TOPOLOGY_SCHEMA_VERSION:
        return False
    nodes = mapping(topology.get("steps"))
    previous = 0
    for key, other in zip(selected, requested, strict=True):
        stage = mapping(nodes.get(key)).get("stage")
        if type(stage) is not int or stage <= 0 or stage < previous:
            return False
        if stage != mapping(nodes.get(other)).get("stage"):
            return False
        previous = stage
    return True


def _receipt(ws: Workspace, names: list[str], meta: dict) -> list[str]:
    raw = ws.started.get("steps")
    if not isinstance(raw, list) or not raw or not all(step_identifier(key) for key in raw):
        return []
    members = set(raw)
    selected = [name for name in names if name in members]
    if len(selected) != len(raw) or not _wave_order(ws, selected, raw):
        return []
    # Resume can start inside a wider plan and omit deliberate skips.
    expected = _selection(names, meta, selected[0], selected[-1])
    skipped = {s["name"] for s in ws.steps if s.get("state") == StateEnum.Skipped}
    if not expected or set(expected) - skipped != members - skipped:
        return []
    return selected


def _planned(ws: Workspace, names: list[str], meta: dict) -> tuple[list[str], str]:
    if ws.started:
        receipt = _receipt(ws, names, meta)
        if receipt:
            return receipt, "run.started"
        ws.issue("plan_mismatch", "run.started")
        return [], "unknown"
    spec = (
        mapping(mapping(ws.snapshot.get("workspaceSpec")).get("flow"))
        if ws.snapshot_current
        else {}
    )
    start = spec.get("fromStepId") or ws.entry.get("start_step")
    end = spec.get("throughStepId") or ws.entry.get("end_step")
    plan = _selection(names, meta, start, end)
    if not plan:
        ws.issue("unknown_scope", "flow")
        return [], "unknown"
    if any(k in meta for k in ("only", "from_step", "through_step")):
        return plan, "run"
    return plan, "snapshot" if spec else "manifest"


def _stop_code(ws: Workspace, step: dict, failure: dict) -> str | None:
    """Use the committed failure or authoritative arbitration for this same attempt."""
    code = failure.get("code")
    if failure.get("confidence") == "confirmed" and identifier(code) and code != "step.killed":
        return code
    obs = mapping(step.get("resource_observation"))
    attempt = obs.get("attempt_id")
    if (
        not identifier(attempt)
        or obs.get("step") != step["name"]
        or obs.get("tool") != step.get("tool")
        or step.get("active_generation_id", attempt) != attempt
    ):
        return None
    # Failed attempts normally have no committed generation. The request binds
    # the observation to this invocation even when a previous head remains.
    folder = ws.step_dir(step)
    request = mapping(ws.read_json(folder / "req.json", limit=MIB)) if folder else {}
    if (
        request.get("attempt_id") != attempt
        or request.get("step") != step["name"]
        or request.get("tool", step.get("tool")) != step.get("tool")
    ):
        return None
    arbitration = mapping(obs.get("arbitration"))
    primary = arbitration.get("primary_code")
    if arbitration.get("confidence") == "confirmed" and identifier(primary):
        return primary
    if code == "step.killed":
        # Only kernel attribution can confirm an OOM. Do not feed untrusted
        # RSS sizes into the classifier's optional pressure estimation.
        keys = (
            "oom_kill_delta",
            "docker_oom_killed",
            "resource_domain_exclusive",
            "victim_identity_verified",
            "evidence_complete",
        )
        reason, confidence, _ = classify_kill_oom({key: obs.get(key) for key in keys})
        return reason if confidence == "confirmed" else None
    return None


def _outcome(
    ws: Workspace, requested: list[dict], meta: dict
) -> tuple[str, str | None, str | None]:
    if not requested:
        return "unknown", None, None
    state = meta.get("state")
    gate = None
    for step in requested:
        failure = mapping(step.get("failure"))
        kind = failure.get("kind")
        if kind == "gate_blocked":
            gate = gate or step["name"]
            continue
        if not kind and step.get("state") not in (StateEnum.Invalid, StateEnum.Imcomplete):
            continue
        if not identifier(kind):
            kind = "unknown"
        failed = step["name"]
        code = _stop_code(ws, step, failure)
        if code in _RESOURCE_CODES or kind in _RESOURCES:
            return "resource_stopped", failed, kind
        if code in _CANCEL_CODES or kind in _CANCELLED:
            return "cancelled", failed, kind
        if kind == "unknown" and isinstance(state, str) and state in _CANCELLED:
            return "cancelled", failed, state
        return "failed", failed, kind
    if gate:
        return "gate_blocked", gate, "gate_blocked"
    if isinstance(state, str) and state in _CANCELLED:
        return "cancelled", None, state
    if state == "failed":
        return "failed", None, "unknown"
    if state not in ("succeeded", "running", None):
        ws.issue("run_mismatch", "run")
        return "unknown", None, None
    values = [step.get("state") for step in requested]
    if state == "running" or StateEnum.Ongoing in values:
        return "running", None, None
    if all(value == StateEnum.Success for value in values):
        return "completed", None, None
    if all(value == StateEnum.Unstart for value in values):
        return "not_started", None, None
    return "partial", None, None


def scope(ws: Workspace) -> tuple[dict, str]:
    """Use execution receipts before the workspace's broader default plan."""
    names = [s["name"] for s in ws.steps]
    meta = ws.run_meta
    plan, source = _planned(ws, names, meta)
    skipped = [s["name"] for s in ws.steps if s.get("state") == StateEnum.Skipped]
    required = [name for name in plan if name not in skipped]
    rows = [s for s in ws.steps if s["name"] in required]
    completed = [
        s["name"] for s in rows if s.get("state") == StateEnum.Success and not s.get("failure")
    ]
    blocked = [s["name"] for s in rows if mapping(s.get("failure")).get("kind") == "gate_blocked"]
    outcome, failed, kind = _outcome(ws, rows, meta)
    # A successful suffix can finish delivery only if omitted upstream work
    # was actually completed or explicitly skipped.
    prior = [s for s in ws.steps if s["name"] not in plan and s["name"] not in skipped]
    full = (
        bool(required)
        and all(s.get("state") == StateEnum.Success and not s.get("failure") for s in prior)
        and required[-1] == [name for name in names if name not in skipped][-1]
    )
    return {
        "startStep": required[0] if required else None,
        "endStep": required[-1] if required else None,
        "requestedSteps": required,
        "skippedSteps": skipped,
        "completedSteps": completed,
        "failedStep": failed,
        "failureKind": kind,
        "blockedSteps": blocked,
        "fullFlow": full,
        "source": source,
    }, outcome
