"""S1 Structural Protocols for ECC Tool SPI & two-level diagnostic normalization.

Four core structural Protocols (replacing bare bool returns):
- ToolAdapter
- ToolDiagnosticExtractor
- ManagedToolRunner
- FallbackPolicy

Result objects (`InvocationReport`, `StepReport`) explicitly forbid implicit
truthiness via `__bool__ -> TypeError` (SPI-05).
"""

import inspect
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from chipcompiler.data.step_config_reads import ConfigRead
from chipcompiler.data.tool.manifest import ToolCapabilityProvision, ToolManifest
from chipcompiler.data.workspace.layout import WorkspaceStepBase
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.diagnostics.core.model import (
    DiagnosticEvidence,
    DiagnosticRecord,
    OutcomeFacts,
    RemediationAction,
    build_diagnostic_record,
)
from chipcompiler.runtime.protocol.invocation import InvocationReport, InvocationSpec
from chipcompiler.runtime.protocol.termination import (
    _ACTIVE_ATTEMPT_ID,
    _ACTIVE_CHILD_TERMINATIONS,
    _ACTIVE_UPSTREAM_GENERATIONS,
    _CONFIDENCE_RANK,
    _FATAL_NATIVE_SIGNALS,
    _IN_STEP_WORKER,
    _STOP_DISPATCH_RANK,
    _STOP_REASON_PRIORITY,
    _TOOL_RESULT_STATUS_RANK,
    MAX_SAFE_INT,
    _exit_rc_rank,
    _merge_stop_events,
    _pick_stop_reason,
    active_attempt_id,
    active_upstream_generations,
    child_termination_collector,
    deduplicate_child_terminations,
    get_active_attempt_id,
    get_active_upstream_generations,
    in_step_worker,
    is_in_step_worker,
    is_valid_nonneg_safe_int,
    merge_upstream_generations,
    normalize_confidence,
    normalize_termination_exit,
    record_child_termination,
    sanitize_termination_record,
    stop_event_matches_scope,
)

StepT = TypeVar("StepT", bound=WorkspaceStepBase)

_RULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$")
_CANONICAL_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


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


@runtime_checkable
class ManagedToolRunner(Protocol):
    def invoke(self, spec: InvocationSpec) -> InvocationReport: ...


_ACTIVE_MANAGED_RUNNER: ContextVar[ManagedToolRunner | None] = ContextVar(
    "_ACTIVE_MANAGED_RUNNER", default=None
)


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


__all__ = [
    "_ACTIVE_ATTEMPT_ID",
    "_ACTIVE_CHILD_TERMINATIONS",
    "_ACTIVE_UPSTREAM_GENERATIONS",
    "_CONFIDENCE_RANK",
    "_FATAL_NATIVE_SIGNALS",
    "_IN_STEP_WORKER",
    "_STOP_DISPATCH_RANK",
    "_STOP_REASON_PRIORITY",
    "_TOOL_RESULT_STATUS_RANK",
    "MAX_SAFE_INT",
    "BoundCapabilities",
    "DiagnosticExtractor",
    "ExtractionContext",
    "FallbackPolicy",
    "FallbackProposal",
    "Finding",
    "ManagedToolRunner",
    "PreparedStep",
    "ProbeContext",
    "ProbeReport",
    "ResolvedFailure",
    "StepReport",
    "ToolAdapter",
    "ToolCapabilityProvision",
    "ToolDiagnosticExtractor",
    "ToolManifest",
    "ToolModule",
    "_exit_rc_rank",
    "_merge_stop_events",
    "_pick_stop_reason",
    "active_attempt_id",
    "active_managed_runner",
    "active_upstream_generations",
    "child_termination_collector",
    "deduplicate_child_terminations",
    "get_active_attempt_id",
    "get_active_managed_runner",
    "get_active_upstream_generations",
    "in_step_worker",
    "is_in_step_worker",
    "is_valid_nonneg_safe_int",
    "merge_upstream_generations",
    "normalize_confidence",
    "normalize_finding_to_diagnostic",
    "normalize_termination_exit",
    "record_child_termination",
    "safe_run_extractor",
    "sanitize_termination_record",
    "stop_event_matches_scope",
    "tool_module_functions",
    "tool_module_members",
]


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
class ToolDiagnosticExtractor(Protocol):
    def extract(
        self,
        source: InvocationReport | Mapping[str, Any],
        context: ExtractionContext,
    ) -> tuple[Finding, ...]: ...


DiagnosticExtractor = ToolDiagnosticExtractor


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
