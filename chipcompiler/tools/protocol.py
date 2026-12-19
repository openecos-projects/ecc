"""S1 Structural Protocols for ECC Tool SPI & two-level diagnostic normalization.

Four core structural Protocols (replacing bare bool returns):
- ToolAdapter
- ToolDiagnosticExtractor
- ManagedToolRunner
- FallbackPolicy

Result objects (`InvocationReport`, `StepReport`) explicitly forbid implicit
truthiness via `__bool__ -> TypeError` (SPI-05).
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, runtime_checkable

from chipcompiler.data import Workspace, WorkspaceStepBase
from chipcompiler.data.step_config_reads import ConfigRead
from chipcompiler.diagnostics.model import (
    DiagnosticEvidence,
    DiagnosticRecord,
    OutcomeFacts,
    RemediationAction,
    build_diagnostic_record,
)

if TYPE_CHECKING:
    from chipcompiler.engine.step.managed import InvocationReport, InvocationSpec

StepT = TypeVar("StepT", bound=WorkspaceStepBase)

_RULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$")
_CANONICAL_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


@dataclass(frozen=True)
class ToolCapabilityProvision:
    capability: str
    major: int
    transport: Literal["exec", "native", "parallel_exec"]
    result_protocol: Literal["tool-result.v1", "native_exception", "adapter_log"]
    mode: str | None = None
    backends: tuple[str, ...] = ()
    extractor: str | None = None
    fallback: str | None = None

    @property
    def versioned_capability(self) -> str:
        return f"{self.capability}@{self.major}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "capability": self.capability,
            "major": self.major,
            "transport": self.transport,
            "result_protocol": self.result_protocol,
        }
        if self.mode is not None:
            out["mode"] = self.mode
        if self.backends:
            out["backends"] = list(self.backends)
        if self.extractor is not None:
            out["extractor"] = self.extractor
        if self.fallback is not None:
            out["fallback"] = self.fallback
        return out


@dataclass(frozen=True)
class ToolManifest:
    """Canonical ToolManifest v1 matching `contracts/tool-manifest.v1.schema.json` (P1-N03)."""

    tool_id: str
    distribution: str
    ownership: Literal["first_party", "third_party"]
    entry: str
    provides: tuple[ToolCapabilityProvision, ...]
    schema_version: int = 1
    adapter_api: int = 1
    deferred: bool = False
    skip_dependency_check: bool = False
    db_lifetime: Literal["shared", "per_step", "none"] = "shared"
    local_rules_path: str | None = None

    @property
    def package(self) -> str:
        return self.distribution

    @property
    def kind(self) -> Literal["first_party", "third_party"]:
        return self.ownership

    @property
    def adapter_entrypoint(self) -> str:
        return self.entry

    @property
    def capabilities(self) -> tuple[str, ...]:
        return tuple(p.versioned_capability for p in self.provides)

    @property
    def extractor_entrypoint(self) -> str | None:
        for p in self.provides:
            if p.extractor:
                return p.extractor
        return None

    @property
    def fallback_entrypoint(self) -> str | None:
        for p in self.provides:
            if p.fallback:
                return p.fallback
        return None

    @property
    def rules_path(self) -> str | None:
        return self.local_rules_path

    @classmethod
    def from_dict(cls, item: Mapping[str, Any]) -> ToolManifest:
        provides = tuple(
            ToolCapabilityProvision(
                capability=str(p["capability"]),
                major=int(p["major"]),
                transport=str(p["transport"]),  # type: ignore[arg-type]
                result_protocol=str(p["result_protocol"]),  # type: ignore[arg-type]
                mode=str(p["mode"]) if p.get("mode") is not None else None,
                backends=tuple(str(b) for b in (p.get("backends") or ())),
                extractor=str(p["extractor"]) if p.get("extractor") is not None else None,
                fallback=str(p["fallback"]) if p.get("fallback") is not None else None,
            )
            for p in (item.get("provides") or ())
        )
        return cls(
            schema_version=int(item.get("schema_version", 1)),
            tool_id=str(item["tool_id"]),
            distribution=str(item["distribution"]),
            ownership=str(item["ownership"]),  # type: ignore[arg-type]
            adapter_api=int(item.get("adapter_api", 1)),
            entry=str(item["entry"]),
            deferred=bool(item.get("deferred", False)),
            skip_dependency_check=bool(item.get("skip_dependency_check", False)),
            db_lifetime=str(item.get("db_lifetime", "shared")),  # type: ignore[arg-type]
            local_rules_path=str(item["local_rules_path"])
            if item.get("local_rules_path") is not None
            else None,
            provides=provides,
        )

    @property
    def expects_tool_result_json(self) -> bool:
        return any(p.result_protocol == "tool-result.v1" for p in self.provides)

    @property
    def closes_db_after_step(self) -> bool:
        return self.db_lifetime == "per_step"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "tool_id": self.tool_id,
            "distribution": self.distribution,
            "ownership": self.ownership,
            "adapter_api": self.adapter_api,
            "entry": self.entry,
            "deferred": self.deferred,
            "skip_dependency_check": self.skip_dependency_check,
            "db_lifetime": self.db_lifetime,
            "provides": [p.to_dict() for p in self.provides],
        }
        if self.local_rules_path is not None:
            out["local_rules_path"] = self.local_rules_path
        return out


@dataclass(frozen=True)
class ProbeContext:
    workspace_dir: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProbeReport:
    available: bool
    tool_id: str
    tool_version: str = "unknown"
    binary_path: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class PreparedStep:
    step_id: str
    step_kind: str
    capability: str
    tool_id: str
    staging_dir: Path
    invocation_specs: tuple[InvocationSpec, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Finding:
    rule_id: str
    rule_version: int
    summary: str
    canonical_code: str | None = None
    substage: str | None = None
    severity: Literal["info", "warning", "error", "blocker"] = "error"
    confidence: Literal["confirmed", "likely", "unknown"] = "confirmed"
    facts: Mapping[str, Any] = field(default_factory=dict)
    evidence: tuple[DiagnosticEvidence, ...] = ()
    actions: tuple[RemediationAction, ...] = ()


@dataclass(frozen=True)
class ExtractionContext:
    step_id: str
    attempt_id: str
    tool_id: str
    tool_version: str
    adapter: str
    local_rules: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class StepReport:
    step_id: str
    attempt_id: str
    tool_id: str
    status: Literal["ok", "failed", "crashed", "timed_out", "cancelled", "violated"]
    invocations: tuple[InvocationReport, ...] = ()
    findings: tuple[Finding, ...] = ()
    diagnostics: tuple[DiagnosticRecord, ...] = ()
    artifacts: tuple[str, ...] = ()
    # Notice: tools can NEVER forge `gate="pass"` directly; kernel evaluates gate independently
    # (SPI-09).
    claimed_gate: str | None = None
    # Typed execution facts returned directly instead of mutating frozen WorkspaceStep objects
    # (P0-N05 / P0-15).
    child_terminations: tuple[Mapping[str, Any], ...] = ()
    committed_generation_id: str | None = None
    committed_generation_dir: Path | None = None
    upstream_generation_ids: Mapping[str, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        raise TypeError(
            "StepReport forbids implicit truthiness (SPI-05); inspect StepReport.status explicitly."
        )


_ACTIVE_CHILD_TERMINATIONS: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "_ACTIVE_CHILD_TERMINATIONS", default=None
)
_ACTIVE_MANAGED_RUNNER: ContextVar[ManagedToolRunner | None] = ContextVar(
    "_ACTIVE_MANAGED_RUNNER", default=None
)
_ACTIVE_ATTEMPT_ID: ContextVar[str | None] = ContextVar("_ACTIVE_ATTEMPT_ID", default=None)
_IN_STEP_WORKER: ContextVar[bool] = ContextVar("_IN_STEP_WORKER", default=False)


@contextmanager
def in_step_worker() -> Iterator[None]:
    """Mark execution as running inside `run_step_worker()` so generation commit is centralized."""
    token = _IN_STEP_WORKER.set(True)
    try:
        yield
    finally:
        _IN_STEP_WORKER.reset(token)


def is_in_step_worker() -> bool:
    """Return True when executing inside `run_step_worker()`."""
    return _IN_STEP_WORKER.get()


_STOP_DISPATCH_RANK: dict[str, int] = {
    "not_sent": 0,
    "sent": 1,
    "blocked_remaining_steps": 2,
    "effective": 3,
}
_TOOL_RESULT_STATUS_RANK: dict[str, int] = {
    "not_expected": 0,
    "ok": 1,
    "missing": 2,
    "mismatch": 3,
    "invalid": 4,
}


_CONFIDENCE_RANK: dict[str, int] = {"confirmed": 0, "likely": 1, "unknown": 2}
_STOP_REASON_PRIORITY: dict[str, int] = {
    "host_protection": 30,
    "job_timeout": 40,
    "step_timeout": 41,
    "startup_timeout": 42,
    "user_cancel": 50,
    "worker_shutdown": 70,
}


def normalize_confidence(raw: object) -> str:
    """Normalize optional/unknown confidence labels deterministically to canonical values."""
    if isinstance(raw, str) and raw in _CONFIDENCE_RANK:
        return raw
    return "unknown"


def merge_upstream_generations(*sources: Mapping[str, object] | None) -> dict[str, str]:
    """Merge upstream step->generation provenance maps and reject conflicting bindings (R8-02)."""
    merged: dict[str, str] = {}
    for src in sources:
        if not isinstance(src, Mapping):
            continue
        for raw_step, raw_gen in src.items():
            step_key = str(raw_step).strip() if raw_step is not None else ""
            gen_val = str(raw_gen).strip() if raw_gen is not None else ""
            if not step_key or not gen_val:
                continue
            existing = merged.get(step_key)
            if existing is not None and existing != gen_val:
                raise ValueError(
                    f"Conflicting upstream generation for step '{step_key}': "
                    f"'{existing}' vs '{gen_val}'"
                )
            merged[step_key] = gen_val
    return merged


def _pick_stop_reason(cur_reason: object, cand_reason: object) -> str | None:
    cur_s = cur_reason if isinstance(cur_reason, str) and cur_reason else None
    cand_s = cand_reason if isinstance(cand_reason, str) and cand_reason else None
    if cur_s is None:
        return cand_s
    if cand_s is None or cur_s == cand_s:
        return cur_s
    cur_key = (_STOP_REASON_PRIORITY.get(cur_s, 999), cur_s)
    cand_key = (_STOP_REASON_PRIORITY.get(cand_s, 999), cand_s)
    return cur_s if cur_key <= cand_key else cand_s


def _merge_stop_events(
    existing_stops: Iterable[Any], new_stops: Iterable[Any]
) -> list[dict[str, Any]]:
    """Merge stop events by event_id deterministically (order-independent seq & reason)."""
    merged: dict[str, dict[str, Any]] = {}
    for raw in (*existing_stops, *new_stops):
        if not isinstance(raw, Mapping):
            continue
        ev_id = str(raw.get("event_id") or "")
        if not ev_id:
            continue
        cand = dict(raw)
        if ev_id not in merged:
            merged[ev_id] = cand
            continue
        cur = merged[ev_id]
        cur_rank = _STOP_DISPATCH_RANK.get(str(cur.get("dispatch_state", "")), -1)
        cand_rank = _STOP_DISPATCH_RANK.get(str(cand.get("dispatch_state", "")), -1)
        raw_cur_seq = cur.get("accepted_seq")
        raw_cand_seq = cand.get("accepted_seq")
        cur_seq: int | None = (
            raw_cur_seq
            if isinstance(raw_cur_seq, int) and not isinstance(raw_cur_seq, bool)
            else None
        )
        cand_seq: int | None = (
            raw_cand_seq
            if isinstance(raw_cand_seq, int) and not isinstance(raw_cand_seq, bool)
            else None
        )
        winning_reason = _pick_stop_reason(cur.get("reason"), cand.get("reason"))
        if cand_rank > cur_rank:
            updated = {**cur, **cand}
            merged[ev_id] = updated
        elif cand_rank < cur_rank:
            updated = dict(cur)
            for k, v in cand.items():
                if updated.get(k) is None and v is not None:
                    updated[k] = v
            merged[ev_id] = updated
        else:
            updated = dict(cur)
            for k in sorted(set(cur.keys()) | set(cand.keys())):
                if k in {"accepted_seq", "reason", "dispatch_state", "event_id"}:
                    continue
                cv = cur.get(k)
                nv = cand.get(k)
                if (
                    cv is None
                    and nv is not None
                    or cv is not None
                    and nv is not None
                    and cv != nv
                    and str(nv) < str(cv)
                ):
                    updated[k] = nv
            merged[ev_id] = updated
        if winning_reason is not None:
            updated["reason"] = winning_reason
        if cur_seq is not None and cand_seq is not None:
            updated["accepted_seq"] = min(cur_seq, cand_seq)
        elif cur_seq is not None:
            updated["accepted_seq"] = cur_seq
        elif cand_seq is not None:
            updated["accepted_seq"] = cand_seq

    def _stop_sort_key(ev: dict[str, Any]) -> tuple[int, str]:
        seq = ev.get("accepted_seq")
        seq_key = seq if isinstance(seq, int) and not isinstance(seq, bool) else (1 << 31)
        return (seq_key, str(ev.get("event_id") or ""))

    return sorted(merged.values(), key=_stop_sort_key)


def deduplicate_child_terminations(
    entries: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse duplicate child termination entries deterministically (order-independent)."""
    by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    ordered_keys: list[tuple[Any, ...]] = []
    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        if isinstance(item.get("stop_events"), list):
            item["stop_events"] = _merge_stop_events((), item["stop_events"])
        if isinstance(item.get("domain_failure_code"), str) and item["domain_failure_code"]:
            item["domain_failure_confidence"] = normalize_confidence(
                item.get("domain_failure_confidence")
            )
        key = (
            item.get("attempt_id"),
            item.get("invocation_id"),
            item.get("tool_id"),
            item.get("raw_returncode"),
            item.get("signal_number"),
        )
        if key not in by_key:
            by_key[key] = item
            ordered_keys.append(key)
        else:
            existing = by_key[key]
            existing["timed_out"] = bool(existing.get("timed_out", False)) or bool(
                item.get("timed_out", False)
            )
            raw_cur_seq = existing.get("accepted_seq")
            raw_new_seq = item.get("accepted_seq")
            cur_seq = (
                raw_cur_seq
                if isinstance(raw_cur_seq, int) and not isinstance(raw_cur_seq, bool)
                else None
            )
            new_seq = (
                raw_new_seq
                if isinstance(raw_new_seq, int) and not isinstance(raw_new_seq, bool)
                else None
            )
            if cur_seq is not None and new_seq is not None:
                existing["accepted_seq"] = min(cur_seq, new_seq)
            elif new_seq is not None:
                existing["accepted_seq"] = new_seq

            cur_eff = existing.get("effective_stop_event_id")
            new_eff = item.get("effective_stop_event_id")
            if (
                isinstance(new_eff, str)
                and new_eff
                and (not isinstance(cur_eff, str) or not cur_eff or new_eff < cur_eff)
            ):
                existing["effective_stop_event_id"] = new_eff

            # Order-independent domain failure selection (confirmed < likely < unknown, then code)
            cand_code = item.get("domain_failure_code")
            if isinstance(cand_code, str) and cand_code:
                cur_code = existing.get("domain_failure_code")
                cand_conf = normalize_confidence(item.get("domain_failure_confidence"))
                cur_conf = normalize_confidence(existing.get("domain_failure_confidence"))
                if (
                    not isinstance(cur_code, str)
                    or not cur_code
                    or (_CONFIDENCE_RANK[cand_conf], cand_code)
                    < (_CONFIDENCE_RANK[cur_conf], cur_code)
                ):
                    existing["domain_failure_code"] = cand_code
                    existing["domain_failure_confidence"] = cand_conf
            cur_tr = str(existing.get("tool_result_status") or "")
            new_tr = str(item.get("tool_result_status") or "")
            if _TOOL_RESULT_STATUS_RANK.get(new_tr, -1) > _TOOL_RESULT_STATUS_RANK.get(cur_tr, -1):
                existing["tool_result_status"] = new_tr
            new_stops = item.get("stop_events")
            if isinstance(new_stops, list) and new_stops:
                existing["stop_events"] = _merge_stop_events(
                    existing.get("stop_events") or (), new_stops
                )
    return [by_key[k] for k in ordered_keys]


@contextmanager
def child_termination_collector() -> Iterator[list[dict[str, Any]]]:
    """Collect per-invocation child waitpid terminations without mutating frozen WorkspaceStep
    (P0-15).

    Nested collectors propagate all recorded entries upward to any outer active collector
    in ``finally`` (including when an exception unwinds), deduplicating by invocation identity.
    """
    parent = _ACTIVE_CHILD_TERMINATIONS.get()
    bucket: list[dict[str, Any]] = []
    token = _ACTIVE_CHILD_TERMINATIONS.set(bucket)
    try:
        yield bucket
    finally:
        _ACTIVE_CHILD_TERMINATIONS.reset(token)
        if parent is not None and bucket:
            merged = deduplicate_child_terminations([*parent, *bucket])
            parent[:] = merged


def record_child_termination(entry: Mapping[str, Any]) -> None:
    """Append one child waitpid fact into the active collector (if any); never mutates
    WorkspaceStep.
    """
    bucket = _ACTIVE_CHILD_TERMINATIONS.get()
    if bucket is not None:
        item = dict(entry)
        if not item.get("attempt_id"):
            active_att = _ACTIVE_ATTEMPT_ID.get()
            if active_att:
                item["attempt_id"] = active_att
        merged = deduplicate_child_terminations([*bucket, item])
        bucket[:] = merged


@contextmanager
def active_managed_runner(runner: ManagedToolRunner | None) -> Iterator[ManagedToolRunner | None]:
    """Bind the active SPI ManagedToolRunner for subprocess adapters in this execution scope."""
    token = _ACTIVE_MANAGED_RUNNER.set(runner)
    try:
        yield runner
    finally:
        _ACTIVE_MANAGED_RUNNER.reset(token)


def get_active_managed_runner() -> ManagedToolRunner | None:
    """Return the active SPI ManagedToolRunner for the current worker step scope, if any."""
    return _ACTIVE_MANAGED_RUNNER.get()


@contextmanager
def active_attempt_id(attempt_id: str | None) -> Iterator[str | None]:
    """Bind the authoritative worker request.attempt_id for all tool invocations in this step."""
    token = _ACTIVE_ATTEMPT_ID.set(attempt_id)
    try:
        yield attempt_id
    finally:
        _ACTIVE_ATTEMPT_ID.reset(token)


def get_active_attempt_id() -> str | None:
    """Return the active worker attempt_id for this step execution, if any."""
    return _ACTIVE_ATTEMPT_ID.get()


@dataclass(frozen=True)
class ResolvedFailure:
    root_execution_id: str
    step_id: str
    attempt_id: str
    tool_id: str
    phase: str
    solver_started: bool
    trusted_typed_gpu_failure: bool
    independent_native_crash: bool
    kernel_oom_killed: bool
    effective_stop: bool
    primary_code: str | None = None
    backend: str = "gpu"


@dataclass(frozen=True)
class BoundCapabilities:
    fallback_already_used: bool
    budget_and_deadline_available: bool
    available_backends: tuple[str, ...] = ("cpu",)


@dataclass(frozen=True)
class FallbackProposal:
    target_backend: str
    reason: str
    slot_key: tuple[str, str, str]  # (root_execution_id, step_id, "gpu_to_cpu")
    preserved_impact: Literal["degraded"] = "degraded"


@runtime_checkable
class ManagedToolRunner(Protocol):
    def invoke(self, spec: InvocationSpec) -> InvocationReport: ...


@runtime_checkable
class ToolDiagnosticExtractor(Protocol):
    def extract(
        self,
        source: InvocationReport | Mapping[str, Any],
        context: ExtractionContext,
    ) -> tuple[Finding, ...]: ...


@runtime_checkable
class ToolAdapter(Protocol):
    manifest: ToolManifest

    def probe(self, runtime: ProbeContext) -> ProbeReport: ...

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep: ...

    def execute(self, step: PreparedStep, runner: ManagedToolRunner) -> StepReport: ...


@runtime_checkable
class FallbackPolicy(Protocol):
    def propose(
        self,
        failure: ResolvedFailure,
        capabilities: BoundCapabilities,
    ) -> FallbackProposal | None: ...


# ---------------------------------------------------------------------------
# S5 Two-Level Diagnostic Normalization & Safe Extractor Execution
# ---------------------------------------------------------------------------


def normalize_finding_to_diagnostic(
    finding: Finding,
    context: ExtractionContext,
    *,
    registered_canonical_codes: frozenset[str] | None = None,
    termination_refs: Sequence[str] = (),
) -> DiagnosticRecord:
    """Validate local rule_id against tool's diagnostic-rules.v1.json and map to canonical code.

    - Unregistered local rule_id -> `tool.protocol_violation` (SPI-07).
    - Experimental rule_maturity -> R4 forces `automatic_allowed = False` (SPI-06).
    - Safe fallback canonical code: `tool.unclassified_failure`.
    """
    rule_entry = context.local_rules.get(finding.rule_id) if context.local_rules else None

    if context.local_rules and rule_entry is None:
        return build_diagnostic_record(
            code="tool.protocol_violation",
            summary=(
                f"Tool '{context.tool_id}' emitted unregistered local rule_id '{finding.rule_id}'."
            ),
            scope="invocation",
            category="contract",
            severity="error",
            confidence="confirmed",
            origin="runtime_fact",
            adapter=context.adapter,
            tool=context.tool_id,
            tool_version=context.tool_version,
            rule_id=finding.rule_id if _RULE_ID_RE.match(finding.rule_id) else "invalid_rule_id",
            rule_version=max(1, finding.rule_version),
            rule_maturity="observed",
            correlation={"step_id": context.step_id, "attempt_id": context.attempt_id},
            termination_refs=list(termination_refs),
            cause_step=context.step_id,
            facts={"unregistered_rule_id": finding.rule_id},
        )

    maturity: Literal["experimental", "observed", "reviewed", "canonical"] = "canonical"
    mapped_code = finding.canonical_code or "tool.unclassified_failure"
    if rule_entry is not None:
        raw_mat = str(rule_entry.get("rule_maturity") or "observed")
        if raw_mat in {"experimental", "observed", "reviewed", "canonical"}:
            maturity = raw_mat  # type: ignore[assignment]
        mapped_code = str(rule_entry.get("canonical_code") or mapped_code)

    if not _CANONICAL_CODE_RE.match(mapped_code):
        mapped_code = "tool.unclassified_failure"
    if registered_canonical_codes is not None and mapped_code not in registered_canonical_codes:
        mapped_code = "tool.unclassified_failure"

    actions = [
        act
        for act in finding.actions
        if not (maturity == "experimental" and act.get("tier") == "auto")
    ]

    outcome: OutcomeFacts = {
        "execution": "failed",
        "domain": "violated" if finding.severity in {"blocker", "error"} else "passed",
        "gate": "not_evaluated",
        "integrity": "unverified",
    }

    return build_diagnostic_record(
        code=mapped_code,
        summary=finding.summary,
        scope="step",
        severity=finding.severity,
        confidence=finding.confidence,
        origin="native",
        adapter=context.adapter,
        tool=context.tool_id,
        tool_version=context.tool_version,
        rule_id=finding.rule_id,
        rule_version=finding.rule_version,
        rule_maturity=maturity,
        correlation={"step_id": context.step_id, "attempt_id": context.attempt_id},
        outcome=outcome,
        termination_refs=list(termination_refs),
        cause_step=context.step_id,
        substage=finding.substage,
        facts=finding.facts,
        evidence=list(finding.evidence),
        actions=actions,
    )


def safe_run_extractor(
    extractor: ToolDiagnosticExtractor,
    source: InvocationReport | Mapping[str, Any],
    context: ExtractionContext,
    *,
    registered_canonical_codes: frozenset[str] | None = None,
    termination_refs: Sequence[str] = (),
) -> tuple[DiagnosticRecord, ...]:
    """Run a ToolDiagnosticExtractor safely without crashing or overriding terminations."""
    try:
        findings = extractor.extract(source, context)
    except Exception as exc:
        fallback = build_diagnostic_record(
            code="engine.extractor_failed",
            summary=(
                f"Diagnostic extractor for '{context.tool_id}' raised {type(exc).__name__}: {exc}"
            ),
            scope="invocation",
            category="engine_internal",
            severity="warning",
            confidence="confirmed",
            origin="runtime_fact",
            adapter=context.adapter,
            tool=context.tool_id,
            tool_version=context.tool_version,
            rule_id="extractor.exception",
            rule_version=1,
            rule_maturity="canonical",
            correlation={"step_id": context.step_id, "attempt_id": context.attempt_id},
            termination_refs=list(termination_refs),
            cause_step=context.step_id,
            facts={"exception_type": type(exc).__name__},
        )
        return (fallback,)

    return tuple(
        normalize_finding_to_diagnostic(
            f,
            context,
            registered_canonical_codes=registered_canonical_codes,
            termination_refs=termination_refs,
        )
        for f in findings
    )


# ---------------------------------------------------------------------------
# Existing module-level flow-step protocol (upgraded to accept StepReport or bool during cutover)
# ---------------------------------------------------------------------------


@runtime_checkable
class ToolModule(Protocol[StepT]):
    """Flow-step tool module contract checked by test/formal/test_tool_module_contract.py."""

    STEP_CONFIG_READS: Mapping[str, tuple[ConfigRead, ...]]

    @staticmethod
    def is_eda_exist() -> bool: ...

    @staticmethod
    def build_step(
        workspace: Workspace,
        step_name: str,
        input_def: Path | None,
        input_verilog: Path | None,
        input_db: Path | str | None = None,
        output_def: Path | None = None,
        output_verilog: Path | None = None,
        output_gds: Path | None = None,
        *,
        step_directory: Path | None = None,
        input_gds: Path | None = None,
    ) -> StepT: ...

    @staticmethod
    def build_step_space(step: StepT) -> None: ...

    @staticmethod
    def build_step_config(workspace: Workspace, step: StepT) -> None: ...

    @staticmethod
    def run_step(workspace: Workspace, step: StepT, ecc_module: object | None = None) -> bool: ...


def tool_module_members() -> list[str]:
    return [*tool_module_functions(), "STEP_CONFIG_READS"]


def tool_module_functions() -> dict[str, inspect.Signature]:
    return {
        name: inspect.signature(member)
        for name, member in inspect.getmembers(ToolModule, predicate=inspect.isfunction)
        if not name.startswith("_")
    }
