"""Canonical ECOS DiagnosticRecord (schema_version=2), EcosError, and structured errors."""

import secrets
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any, Literal, NotRequired, TypedDict, cast

from chipcompiler.utility.version import ecc_version

from .jcs import compute_diagnostic_fingerprint, compute_security_digest_jcs

DIAGNOSTIC_SCHEMA_VERSION = 2
ECOS_ERROR_SCHEMA_VERSION = 1


class Confidence(StrEnum):
    CONFIRMED = "confirmed"
    LIKELY = "likely"
    UNKNOWN = "unknown"


class DiagnosticSeverity(StrEnum):
    BLOCKER = "blocker"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    # Legacy alias retained ONLY as Python enum member mapping to 'info' during direct cutover
    NOTICE = "info"


class ActionTier(StrEnum):
    AUTO = "auto"
    GUIDED = "guided"
    DECISION = "decision"


class RuleMaturity(StrEnum):
    EXPERIMENTAL = "experimental"
    OBSERVED = "observed"
    REVIEWED = "reviewed"
    CANONICAL = "canonical"


class RemediationAction(TypedDict):
    id: str
    tier: str
    label_key: str
    label_fallback: str
    ui_target: NotRequired[str | None]
    evidence_ref: NotRequired[str | None]
    allowed_knobs: NotRequired[list[str]]
    rerun_from_step: NotRequired[str | None]
    prefer_fork: NotRequired[bool]
    cli_command: NotRequired[str | None]
    params: NotRequired[dict[str, object]]


class DiagnosticProducer(TypedDict):
    component: str
    adapter: str
    tool: str
    tool_version: str
    rule_id: str
    rule_version: int
    rule_maturity: Literal["experimental", "observed", "reviewed", "canonical"]


class DiagnosticCorrelation(TypedDict, total=False):
    trace_id: str | None
    project_id: str | None
    workspace_id: str | None
    workspace_revision: int | None
    job_id: str | None
    job_attempt: int | None
    run_id: str | None
    step_id: str | None
    attempt_id: str | None
    invocation_id: str | None


class OutcomeFacts(TypedDict):
    execution: Literal["completed", "failed", "crashed", "timed_out", "cancelled", "interrupted"]
    domain: Literal[
        "passed",
        "invalid_input",
        "infeasible",
        "violated",
        "different",
        "inconclusive",
        "unsupported",
        "unverified",
        "unknown",
        "not_applicable",
    ]
    gate: Literal["pass", "fail", "unknown", "not_evaluated"]
    integrity: Literal["verified", "partial", "stale", "corrupt", "unverified"]


class DiagnosticRelation(TypedDict):
    type: Literal["caused_by", "blocked_by", "derived_from", "supersedes", "related_to"]
    target_occurrence_id: str


class PrivacyTags(TypedDict):
    sensitivity: Literal["public", "project", "confidential", "secret"]
    data_types: list[str]
    allowed_purposes: list[str]
    handling: list[str]


class DiagnosticEvidence(TypedDict, total=False):
    type: str
    artifact_ref: str
    path: str
    invocation_id: str | None
    line: int
    end_line: int
    level: str
    trust: str
    text: str
    start_line: int
    start_column: int
    end_column: int
    excerpt: str
    generation_id: str
    coordinate_space: Literal["design_dbu"]
    dbu_per_micron: int
    bbox: list[int]
    layer: str
    rule: str
    section: str | None
    metric_key: str | None
    observed: object
    limit: object
    unit: str | None
    item: str


class DiagnosticRecord(TypedDict):
    schema_version: Literal[2]
    occurrence_id: str
    fingerprint: str
    scope: Literal[
        "project", "workspace", "flow", "step", "invocation", "tool", "artifact", "environment"
    ]
    category: str
    code: str
    severity: Literal["info", "warning", "error", "blocker"]
    confidence: Literal["confirmed", "likely", "unknown"]
    origin: Literal["native", "runtime_fact", "unknown"]
    producer: DiagnosticProducer
    correlation: DiagnosticCorrelation
    outcome: OutcomeFacts
    termination_refs: list[str]
    relations: list[DiagnosticRelation]
    summary: str
    facts: dict[str, object]
    evidence: list[DiagnosticEvidence]
    actions: list[RemediationAction]
    privacy_tags: PrivacyTags
    cause_step: NotRequired[str | None]
    substage: NotRequired[str | None]
    recovery_start_step: NotRequired[str | None]
    blocked_steps: NotRequired[list[str]]
    affected_steps: NotRequired[list[str]]
    message_key: NotRequired[str | None]
    repro_ref: NotRequired[str | None]


class DiagnosticSummary(TypedDict):
    occurrence_id: str
    fingerprint: str
    code: str
    category: str
    severity: Literal["info", "warning", "error", "blocker"]
    confidence: Literal["confirmed", "likely", "unknown"]
    origin: Literal["native", "runtime_fact", "unknown"]
    summary: str
    outcome: OutcomeFacts
    step_id: NotRequired[str | None]
    tool: NotRequired[str | None]
    rule_id: NotRequired[str | None]
    rule_maturity: NotRequired[str | None]


class EcosError(TypedDict):
    schema_version: Literal[1]
    occurrence_id: str
    code: str
    category: str
    retryable: bool
    retry_mode: Literal[
        "never", "transient", "after_reset", "with_changes", "with_resources", "reconcile_remote"
    ]
    message: str
    request_id: NotRequired[str | None]
    trace_id: NotRequired[str | None]
    message_key: NotRequired[str | None]
    field_errors: NotRequired[list[dict[str, str]]]
    details: NotRequired[dict[str, object]]
    diagnostic: NotRequired[DiagnosticSummary]


def make_occurrence_id(prefix: Literal["diag", "err"] = "diag") -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def infer_category(code: str) -> str:
    if code.startswith("tool.") and code in {
        "tool.segfault",
        "tool.abort",
        "tool.bus_error",
        "tool.floating_point_exception",
        "tool.illegal_instruction",
    }:
        return "tool_crash"
    if code.startswith("resource."):
        return "resource"
    if code.startswith(("workspace.busy", "workspace.revision", "workspace.snapshot")):
        return "concurrency"
    if code.startswith(("contract.", "diagnostic.", "toolchain.")):
        return "contract"
    if code.startswith(("auth.", "security.")):
        return "auth_security"
    if code.startswith("quota."):
        return "quota"
    if code.startswith(
        (
            "synthesis.",
            "placement.",
            "routing.",
            "sta.",
            "drc.",
            "lvs.",
            "formal.",
            "macro.",
            "checklist.",
        )
    ):
        return "domain_gate"
    if code.startswith(("input.", "source.", "config.", "param.", "pdk.", "project.")):
        return "validation"
    if code.startswith(("engine.", "worker.")):
        return "engine_internal"
    return "domain_gate"


def diagnostic_fingerprint(*parts: object) -> str:
    """Compute a deterministic v2:<32-hex> RFC 8785 JCS fingerprint."""
    digest = compute_security_digest_jcs(list(parts))[:32]
    return f"v2:{digest}"


def _normalize_severity(severity: str) -> Literal["info", "warning", "error", "blocker"]:
    if severity == "notice":
        return "info"
    if severity in {"info", "warning", "error", "blocker"}:
        return severity  # type: ignore[return-value]
    return "error"


def _normalize_ui_target(ui_target: str) -> str | None:
    allowed = {
        "open_params",
        "open_rtl",
        "open_layout",
        "open_log",
        "open_macro_editor",
        "export_bundle",
        "recreate_workspace",
    }
    if ui_target in allowed:
        return ui_target
    mapping = {
        "chip_viewer.macro_placement": "open_macro_editor",
        "step_config": "open_params",
        "params": "open_params",
        "rtl": "open_rtl",
        "layout": "open_layout",
        "log": "open_log",
    }
    return mapping.get(ui_target)


def make_action(
    id: str,
    label_fallback: str,
    *,
    tier: ActionTier = ActionTier.GUIDED,
    label_key: str = "",
    ui_target: str = "",
    params: dict[str, object] | None = None,
    cli_command: str = "",
    invalidates_steps: list[str] | None = None,
    rerun_from_step: str = "",
    prefer_fork: bool | None = None,
    allowed_knobs: list[str] | None = None,
    evidence_ref: str | None = None,
) -> RemediationAction:
    _ = (cli_command, invalidates_steps)  # Never emit executable shell strings into schema actions.
    action: RemediationAction = {
        "id": id,
        "tier": tier.value if isinstance(tier, ActionTier) else str(tier),
        "label_key": label_key or f"diagnostic.action.{id}",
        "label_fallback": label_fallback,
    }
    normalized_target = _normalize_ui_target(ui_target) if ui_target else None
    if normalized_target:
        action["ui_target"] = normalized_target
    if evidence_ref:
        action["evidence_ref"] = evidence_ref
    if allowed_knobs:
        action["allowed_knobs"] = list(allowed_knobs)
    if params:
        action["params"] = {
            str(k): v
            for k, v in params.items()
            if isinstance(v, (str, int, float, bool)) or v is None
        }
    if rerun_from_step:
        action["rerun_from_step"] = rerun_from_step
    if prefer_fork is not None:
        action["prefer_fork"] = prefer_fork
    return action


def build_diagnostic_record(
    *,
    code: str,
    summary: str,
    scope: Literal[
        "project", "workspace", "flow", "step", "invocation", "tool", "artifact", "environment"
    ] = "step",
    category: str | None = None,
    severity: str = "blocker",
    confidence: Literal["confirmed", "likely", "unknown"] = "confirmed",
    origin: Literal["native", "runtime_fact", "unknown"] = "native",
    component: str = "ecc",
    adapter: str = "ecc_core",
    tool: str = "ecc",
    tool_version: str | None = None,
    rule_id: str | None = None,
    rule_version: int = 1,
    rule_maturity: Literal["experimental", "observed", "reviewed", "canonical"] = "canonical",
    correlation: Mapping[str, Any] | None = None,
    outcome: OutcomeFacts | None = None,
    termination_refs: list[str] | None = None,
    cause_step: str | None = None,
    substage: str | None = None,
    recovery_start_step: str | None = None,
    blocked_steps: list[str] | None = None,
    affected_steps: list[str] | None = None,
    relations: list[DiagnosticRelation] | None = None,
    facts: Mapping[str, object] | None = None,
    evidence: list[DiagnosticEvidence] | None = None,
    actions: list[RemediationAction] | None = None,
    repro_ref: str | None = None,
    termination_signal_or_type: str | None = None,
    privacy_tags: PrivacyTags | None = None,
    occurrence_id: str | None = None,
) -> DiagnosticRecord:
    resolved_category = category or infer_category(code)
    resolved_outcome: OutcomeFacts = outcome or {
        "execution": "crashed" if resolved_category == "tool_crash" else "failed",
        "domain": "unknown" if resolved_category == "tool_crash" else "invalid_input",
        "gate": "not_evaluated",
        "integrity": "unverified",
    }
    scalar_facts: dict[str, object] = {}
    if facts:
        for k, v in facts.items():
            if isinstance(v, (str, int, float, bool)) or v is None:
                scalar_facts[str(k)] = v

    fp = compute_diagnostic_fingerprint(
        code=code,
        scope=scope,
        canonical_step_token=cause_step or (correlation.get("step_id") if correlation else None),
        tool_name=tool,
        substage=substage,
        termination_signal_or_type=termination_signal_or_type,
        normalized_public_fact_signature=scalar_facts or None,
    )
    record: DiagnosticRecord = {
        "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "occurrence_id": occurrence_id or make_occurrence_id("diag"),
        "fingerprint": fp,
        "scope": scope,
        "category": resolved_category,
        "code": code,
        "severity": _normalize_severity(severity),
        "confidence": confidence,
        "origin": origin,
        "producer": {
            "component": component,
            "adapter": adapter,
            "tool": tool,
            "tool_version": tool_version if tool_version is not None else ecc_version(),
            "rule_id": rule_id or code,
            "rule_version": max(1, int(rule_version)),
            "rule_maturity": rule_maturity,
        },
        "correlation": cast(DiagnosticCorrelation, dict(correlation)) if correlation else {},
        "outcome": resolved_outcome,
        "termination_refs": list(termination_refs or []),
        "relations": list(relations or []),
        "summary": summary[:1024] if summary else code,
        "facts": scalar_facts,
        "evidence": list(evidence or []),
        "actions": list(actions or []),
        "privacy_tags": privacy_tags
        or {
            "sensitivity": "project",
            "data_types": ["runtime"],
            "allowed_purposes": ["local_diagnostics", "platform_ops", "support_export"],
            "handling": ["display", "summarize"],
        },
    }
    if cause_step:
        record["cause_step"] = cause_step
    if substage:
        record["substage"] = substage
    if recovery_start_step:
        record["recovery_start_step"] = recovery_start_step
    if blocked_steps:
        record["blocked_steps"] = list(blocked_steps)
    if affected_steps:
        record["affected_steps"] = list(affected_steps)
    if repro_ref:
        record["repro_ref"] = repro_ref
    return record


def diagnostic_to_summary(record: DiagnosticRecord) -> DiagnosticSummary:
    summary: DiagnosticSummary = {
        "occurrence_id": record["occurrence_id"],
        "fingerprint": record["fingerprint"],
        "code": record["code"],
        "category": record["category"],
        "severity": record["severity"],
        "confidence": record["confidence"],
        "origin": record["origin"],
        "summary": record["summary"][:512],
        "outcome": record["outcome"],
    }
    step_id = record.get("cause_step") or record.get("correlation", {}).get("step_id")
    if step_id:
        summary["step_id"] = str(step_id)
    producer = record.get("producer")
    if producer:
        summary["tool"] = producer["tool"]
        summary["rule_id"] = producer["rule_id"]
        summary["rule_maturity"] = producer["rule_maturity"]
    return summary


def build_ecos_error(
    *,
    code: str,
    message: str,
    category: str | None = None,
    retryable: bool = False,
    retry_mode: Literal[
        "never", "transient", "after_reset", "with_changes", "with_resources", "reconcile_remote"
    ] = "never",
    request_id: str | None = None,
    trace_id: str | None = None,
    message_key: str | None = None,
    details: Mapping[str, object] | None = None,
    diagnostic: DiagnosticRecord | DiagnosticSummary | None = None,
    occurrence_id: str | None = None,
) -> EcosError:
    envelope: EcosError = {
        "schema_version": ECOS_ERROR_SCHEMA_VERSION,
        "occurrence_id": occurrence_id or make_occurrence_id("err"),
        "code": code,
        "category": category or infer_category(code),
        "retryable": retryable,
        "retry_mode": retry_mode,
        "message": message[:1024] if message else code,
    }
    if request_id is not None:
        envelope["request_id"] = request_id
    if trace_id is not None:
        envelope["trace_id"] = trace_id
    if message_key is not None:
        envelope["message_key"] = message_key
    if details:
        envelope["details"] = {
            str(k): v
            for k, v in details.items()
            if isinstance(v, (str, int, float, bool)) or v is None
        }
    if diagnostic is not None:
        if "producer" in diagnostic:
            envelope["diagnostic"] = diagnostic_to_summary(diagnostic)  # type: ignore[arg-type]
        else:
            envelope["diagnostic"] = diagnostic  # type: ignore[assignment]
    return envelope


# ---------------------------------------------------------------------------
# Control-flow exception hierarchy (no per-error-code subclass explosion)
# ---------------------------------------------------------------------------


class EccError(RuntimeError):
    """Base structured exception for ECC control-flow boundaries."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        category: str | None = None,
        exit_code: int = 1,
        retryable: bool = False,
        retry_mode: Literal[
            "never",
            "transient",
            "after_reset",
            "with_changes",
            "with_resources",
            "reconcile_remote",
        ] = "never",
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.category = category or infer_category(code)
        self.exit_code = exit_code
        self.retryable = retryable
        self.retry_mode: Literal[
            "never",
            "transient",
            "after_reset",
            "with_changes",
            "with_resources",
            "reconcile_remote",
        ] = retry_mode
        self.details = dict(details) if details else {}

    def to_ecos_error(
        self, *, request_id: str | None = None, trace_id: str | None = None
    ) -> EcosError:
        return build_ecos_error(
            code=self.code,
            message=self.message,
            category=self.category,
            retryable=self.retryable,
            retry_mode=self.retry_mode,
            request_id=request_id,
            trace_id=trace_id,
            details=self.details or None,
        )


class ContractError(EccError):
    """Raised when workspace/manifest/tool schema contracts are incompatible (exit 23)."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, object] | None = None):
        super().__init__(
            code, message, category="contract", exit_code=23, retryable=False, details=details
        )


class WorkspaceError(EccError):
    """Raised on workspace lock/revision/storage boundary errors."""


class ToolLoadError(EccError):
    """Raised when a tool adapter cannot be resolved, validated, or fails dependency probe."""

    def __init__(
        self,
        tool_id: str,
        reason: str,
        *,
        code: str = "tool.load_failed",
        details: Mapping[str, object] | None = None,
    ) -> None:
        merged = {"tool_id": tool_id, **(dict(details) if details else {})}
        super().__init__(
            code,
            f"Failed to load tool '{tool_id}': {reason}",
            category="contract" if code == "tool.untrusted_entrypoint" else "external_dependency",
            exit_code=23 if code == "tool.untrusted_entrypoint" else 1,
            retryable=False,
            details=merged,
        )
        self.tool_id = tool_id
        self.reason = reason


class ToolInvocationError(EccError):
    """Raised when a managed tool invocation fails protocol or execution constraints."""


@dataclass(frozen=True)
class StructuredStepError:
    code: str
    message: str
    kind: str = "input_error"
    substage: str = ""
    hint: str = ""
    confidence: str = "confirmed"
    facts: dict[str, object] | None = None
    actions: list[RemediationAction] | None = None
    termination_refs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {key: value for key, value in asdict(self).items() if value}

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "StructuredStepError":
        def text(key: str, default: str = "") -> str:
            value = data.get(key, default)
            if not isinstance(value, str):
                raise ValueError(f"structured_error.{key} must be a string")
            return value

        code, message = text("code"), text("message")
        if not code or not message:
            raise ValueError("structured_error requires a code and message")
        facts, actions = data.get("facts"), data.get("actions")
        if facts is not None and not isinstance(facts, dict):
            raise ValueError("structured_error.facts must be an object")
        _action_req_keys = ("id", "tier", "label_key", "label_fallback")
        if actions is not None and not (
            isinstance(actions, list)
            and all(
                isinstance(a, dict) and all(isinstance(a.get(k), str) for k in _action_req_keys)
                for a in actions
            )
        ):
            raise ValueError("invalid structured_error.actions")
        term_refs = data.get("termination_refs")
        refs_tuple = (
            tuple(str(r) for r in term_refs) if isinstance(term_refs, (list, tuple)) else ()
        )
        return cls(
            code,
            message,
            text("kind", "input_error"),
            text("substage"),
            text("hint"),
            Confidence(text("confidence", "confirmed")),
            facts,
            actions,
            refs_tuple,
        )


class StepDiagnosticError(RuntimeError):
    def __init__(self, error: StructuredStepError):
        super().__init__(error.message)
        self.error = error
