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
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeGuard, TypeVar, runtime_checkable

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
_ACTIVE_UPSTREAM_GENERATIONS: ContextVar[Mapping[str, str] | None] = ContextVar(
    "_ACTIVE_UPSTREAM_GENERATIONS", default=None
)
_IN_STEP_WORKER: ContextVar[bool] = ContextVar("_IN_STEP_WORKER", default=False)

MAX_SAFE_INT = 9_007_199_254_740_991


def is_valid_nonneg_safe_int(value: object) -> TypeGuard[int]:
    """Strict non-negative JS safe integer validator shared across merging and D5 (R10-10)."""
    return type(value) is int and 0 <= value <= MAX_SAFE_INT


@contextmanager
def active_upstream_generations(upstream: Mapping[str, str]) -> Iterator[None]:
    """Bind immutable authoritative request upstream provenance for the active step attempt."""
    snapshot = dict(upstream)
    token = _ACTIVE_UPSTREAM_GENERATIONS.set(snapshot)
    try:
        yield
    finally:
        _ACTIVE_UPSTREAM_GENERATIONS.reset(token)


def get_active_upstream_generations() -> dict[str, str]:
    """Return a fresh copy of the active step's authoritative upstream provenance map."""
    current = _ACTIVE_UPSTREAM_GENERATIONS.get()
    return dict(current) if current is not None else {}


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


def stop_event_matches_scope(
    ev: object,
    *,
    attempt_id: str | None = None,
    invocation_id: str | None = None,
) -> bool:
    """Reject any stop event explicitly bound to a foreign attempt_id or invocation_id,
    checking both top-level fields and nested ``runtime_identity`` (R10-09 / R11-08).
    """
    if not isinstance(ev, Mapping):
        return False
    rt = ev.get("runtime_identity")
    rt_map = rt if isinstance(rt, Mapping) else None

    ev_att = ev.get("attempt_id")
    rt_att = rt_map.get("attempt_id") if rt_map is not None else None
    norm_ev_att = ev_att if isinstance(ev_att, str) and ev_att else None
    norm_rt_att = rt_att if isinstance(rt_att, str) and rt_att else None
    if norm_ev_att is not None and norm_rt_att is not None and norm_ev_att != norm_rt_att:
        return False
    resolved_att = norm_ev_att or norm_rt_att
    if attempt_id and resolved_att is not None and resolved_att != attempt_id:
        return False

    ev_inv = ev.get("invocation_id")
    rt_inv = rt_map.get("invocation_id") if rt_map is not None else None
    norm_ev_inv = ev_inv if isinstance(ev_inv, str) and ev_inv else None
    norm_rt_inv = rt_inv if isinstance(rt_inv, str) and rt_inv else None
    if norm_ev_inv is not None and norm_rt_inv is not None and norm_ev_inv != norm_rt_inv:
        return False
    resolved_inv = norm_ev_inv or norm_rt_inv
    return not (invocation_id and resolved_inv is not None and resolved_inv != invocation_id)


_FATAL_NATIVE_SIGNALS = frozenset({4, 6, 7, 8, 11})


def _exit_rc_rank(rc: int) -> tuple[int, int]:
    if rc < 0:
        sig = -rc
        if sig in _FATAL_NATIVE_SIGNALS:
            return (0, sig)
        return (1, sig)
    if rc != 0:
        return (2, rc)
    return (3, 0)


def normalize_termination_exit(
    term: Mapping[str, Any] | None,
    *,
    raw_returncode: object = None,
    signal_number: object = None,
) -> tuple[int | None, int | None]:
    """Extract canonical ``(raw_returncode, signal_number)`` across flat fields and nested
    ``observed_exit``, deterministically preserving confirmed fatal native signals (R12-01).
    """
    candidate_rcs: list[int] = []

    def _add_rc(val: object) -> None:
        if type(val) is int:
            candidate_rcs.append(val)

    def _add_sig(val: object) -> None:
        if type(val) is int and val > 0:
            candidate_rcs.append(-val)

    _add_rc(raw_returncode)
    _add_sig(signal_number)
    if isinstance(term, Mapping):
        _add_rc(term.get("raw_returncode"))
        _add_sig(term.get("signal_number"))
        obs_exit = term.get("observed_exit")
        if isinstance(obs_exit, Mapping):
            _add_rc(obs_exit.get("raw_returncode"))
            _add_sig(obs_exit.get("signal_number"))

    if not candidate_rcs:
        return None, None
    best_rc = min(candidate_rcs, key=_exit_rc_rank)
    best_sig = -best_rc if best_rc < 0 else None
    return best_rc, best_sig


def sanitize_termination_record(
    raw_term: object,
    *,
    attempt_id: str | None = None,
    expected_invocation_id: str | None = None,
    allow_untagged_attempt: bool = False,
) -> dict[str, Any] | None:
    """Validate attempt & invocation identity (top-level + nested ``runtime_identity``), filter
    foreign stop events, and clear dangling ``effective_stop_event_id`` references (R10-09/R10-10).
    """
    if not isinstance(raw_term, Mapping):
        return None
    top_att = raw_term.get("attempt_id")
    rt = raw_term.get("runtime_identity")
    rt_map = rt if isinstance(rt, Mapping) else None
    rt_att = rt_map.get("attempt_id") if rt_map is not None else None
    norm_top_att = top_att if isinstance(top_att, str) and top_att else None
    norm_rt_att = rt_att if isinstance(rt_att, str) and rt_att else None
    if norm_top_att is not None and norm_rt_att is not None and norm_top_att != norm_rt_att:
        return None
    resolved_att = norm_top_att or norm_rt_att
    if attempt_id is not None:
        if resolved_att is not None and resolved_att != attempt_id:
            return None
        if not allow_untagged_attempt and resolved_att != attempt_id:
            return None
        resolved_att = attempt_id

    top_inv = raw_term.get("invocation_id")
    rt_inv = rt_map.get("invocation_id") if rt_map is not None else None
    norm_top_inv = top_inv if isinstance(top_inv, str) and top_inv else None
    norm_rt_inv = rt_inv if isinstance(rt_inv, str) and rt_inv else None
    if norm_top_inv is not None and norm_rt_inv is not None and norm_top_inv != norm_rt_inv:
        return None
    resolved_inv = norm_top_inv or norm_rt_inv
    if (
        expected_invocation_id
        and resolved_inv is not None
        and resolved_inv != expected_invocation_id
    ):
        return None
    effective_inv = resolved_inv or (expected_invocation_id or None)

    cleaned: dict[str, Any] = dict(raw_term)
    if resolved_att is not None:
        cleaned["attempt_id"] = resolved_att
    if effective_inv is not None:
        cleaned["invocation_id"] = effective_inv

    if "accepted_seq" in cleaned and not is_valid_nonneg_safe_int(cleaned["accepted_seq"]):
        cleaned.pop("accepted_seq", None)

    raw_stops = cleaned.get("stop_events")
    foreign_ev_ids: set[str] = set()
    kept_ev_ids: set[str] = set()
    scoped_stops: list[dict[str, Any]] = []
    if isinstance(raw_stops, list):
        for ev in raw_stops:
            if stop_event_matches_scope(ev, attempt_id=resolved_att, invocation_id=effective_inv):
                ev_copy = dict(ev)
                if "accepted_seq" in ev_copy and not is_valid_nonneg_safe_int(
                    ev_copy["accepted_seq"]
                ):
                    ev_copy.pop("accepted_seq", None)
                scoped_stops.append(ev_copy)
                ev_id = ev_copy.get("event_id")
                if isinstance(ev_id, str) and ev_id:
                    kept_ev_ids.add(ev_id)
            elif isinstance(ev, Mapping):
                ev_id = ev.get("event_id")
                if isinstance(ev_id, str) and ev_id:
                    foreign_ev_ids.add(ev_id)
        cleaned["stop_events"] = scoped_stops

    if "timed_out" in cleaned:
        cleaned["timed_out"] = cleaned.get("timed_out") is True
    if "effective_stop_event_id" in cleaned:
        raw_eff_id = cleaned.get("effective_stop_event_id")
        if not (isinstance(raw_eff_id, str) and raw_eff_id and raw_eff_id in kept_ev_ids):
            cleaned["effective_stop_event_id"] = None

    # R12-01: Normalize nested observed_exit into flat canonical fields BEFORE projection,
    # deduplication, precommit gating, and D5 arbitration so confirmed fatal native exits can
    # never vanish due to record representation or ordering.
    norm_rc, norm_sig = normalize_termination_exit(cleaned)
    if norm_rc is not None:
        cleaned["raw_returncode"] = norm_rc
        cleaned["signal_number"] = norm_sig
        if isinstance(cleaned.get("observed_exit"), Mapping):
            obs_copy = dict(cleaned["observed_exit"])
            obs_copy["raw_returncode"] = norm_rc
            obs_copy["signal_number"] = norm_sig
            cleaned["observed_exit"] = obs_copy
    else:
        if "raw_returncode" in cleaned and type(cleaned["raw_returncode"]) is not int:
            cleaned["raw_returncode"] = None
        if "signal_number" in cleaned and not (
            type(cleaned["signal_number"]) is int and cleaned["signal_number"] > 0
        ):
            cleaned["signal_number"] = None
    return cleaned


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
        if "accepted_seq" in cand and not is_valid_nonneg_safe_int(cand["accepted_seq"]):
            cand.pop("accepted_seq", None)
        if ev_id not in merged:
            merged[ev_id] = cand
            continue
        cur = merged[ev_id]
        cur_rank = _STOP_DISPATCH_RANK.get(str(cur.get("dispatch_state", "")), -1)
        cand_rank = _STOP_DISPATCH_RANK.get(str(cand.get("dispatch_state", "")), -1)
        raw_cur_seq = cur.get("accepted_seq")
        raw_cand_seq = cand.get("accepted_seq")
        cur_seq: int | None = raw_cur_seq if is_valid_nonneg_safe_int(raw_cur_seq) else None
        cand_seq: int | None = raw_cand_seq if is_valid_nonneg_safe_int(raw_cand_seq) else None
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
        else:
            updated.pop("accepted_seq", None)

    def _stop_sort_key(ev: dict[str, Any]) -> tuple[int, str]:
        seq = ev.get("accepted_seq")
        seq_key = seq if is_valid_nonneg_safe_int(seq) else (MAX_SAFE_INT + 1)
        return (seq_key, str(ev.get("event_id") or ""))

    return sorted(merged.values(), key=_stop_sort_key)


def deduplicate_child_terminations(
    entries: Iterable[Mapping[str, Any]],
    *,
    attempt_id: str | None = None,
) -> list[dict[str, Any]]:
    """Sanitize and collapse duplicate child termination entries deterministically (R10-09)."""
    by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    ordered_keys: list[tuple[Any, ...]] = []
    for raw in entries:
        item = sanitize_termination_record(
            raw,
            attempt_id=attempt_id,
            allow_untagged_attempt=(attempt_id is None),
        )
        if item is None:
            continue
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
            cur_seq = raw_cur_seq if is_valid_nonneg_safe_int(raw_cur_seq) else None
            new_seq = raw_new_seq if is_valid_nonneg_safe_int(raw_new_seq) else None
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
            merged_rc, merged_sig = normalize_termination_exit(
                existing,
                raw_returncode=item.get("raw_returncode"),
                signal_number=item.get("signal_number"),
            )
            if isinstance(item.get("observed_exit"), Mapping):
                merged_rc, merged_sig = normalize_termination_exit(
                    item,
                    raw_returncode=merged_rc,
                    signal_number=merged_sig,
                )
            if merged_rc is not None:
                existing["raw_returncode"] = merged_rc
                existing["signal_number"] = merged_sig
            if isinstance(item.get("observed_exit"), Mapping):
                cur_obs = existing.get("observed_exit")
                merged_obs = dict(cur_obs) if isinstance(cur_obs, Mapping) else {}
                for ok_k, ok_v in item["observed_exit"].items():
                    if merged_obs.get(ok_k) is None and ok_v is not None:
                        merged_obs[ok_k] = ok_v
                if merged_rc is not None:
                    merged_obs["raw_returncode"] = merged_rc
                    merged_obs["signal_number"] = merged_sig
                existing["observed_exit"] = merged_obs
            new_stops = item.get("stop_events")
            if isinstance(new_stops, list) and new_stops:
                existing["stop_events"] = _merge_stop_events(
                    existing.get("stop_events") or (), new_stops
                )
    return [by_key[k] for k in ordered_keys]


@contextmanager
def child_termination_collector() -> Iterator[list[dict[str, Any]]]:
    """Collect per-invocation child waitpid terminations without mutating frozen WorkspaceStep
    (P0-15 / R10-09).

    Sanitizes against the active attempt before deduplicating and propagating upward.
    """
    parent = _ACTIVE_CHILD_TERMINATIONS.get()
    bucket: list[dict[str, Any]] = []
    token = _ACTIVE_CHILD_TERMINATIONS.set(bucket)
    try:
        yield bucket
    finally:
        _ACTIVE_CHILD_TERMINATIONS.reset(token)
        if parent is not None and bucket:
            active_att = _ACTIVE_ATTEMPT_ID.get()
            merged = deduplicate_child_terminations([*parent, *bucket], attempt_id=active_att)
            parent[:] = merged


def record_child_termination(entry: Mapping[str, Any]) -> None:
    """Sanitize and append one child waitpid fact into the active collector (R10-09)."""
    bucket = _ACTIVE_CHILD_TERMINATIONS.get()
    if bucket is not None:
        active_att = _ACTIVE_ATTEMPT_ID.get()
        cleaned = sanitize_termination_record(
            entry,
            attempt_id=active_att,
            allow_untagged_attempt=True,
        )
        if cleaned is None:
            return
        merged = deduplicate_child_terminations([*bucket, cleaned], attempt_id=active_att)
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
