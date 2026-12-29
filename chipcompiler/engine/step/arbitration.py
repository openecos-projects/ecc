"""ADR-D5 Single Authoritative Pure Function Outcome Resolver (Python).

Mathematically identical to `@ecos/error-core/src/arbitration.ts`.
Zero side effects, deterministic, permutation-invariant over `stop_decisions`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

FATAL_NATIVE_SIGNAL_CODES: dict[int, str] = {
    4: "tool.illegal_instruction",
    6: "tool.abort",
    7: "tool.bus_error",
    8: "tool.floating_point_exception",
    11: "tool.segfault",
}

STOP_REASON_CODE: dict[str, str] = {
    "host_protection": "resource.host_protection",
    "job_timeout": "resource.wall_timeout",
    "step_timeout": "resource.step_timeout",
    "startup_timeout": "resource.startup_timeout",
    "user_cancel": "operation.cancelled",
    "worker_shutdown": "worker.interrupted",
}

STOP_CONFLICT_PRIORITY: dict[str, int] = {
    "host_protection": 30,
    "job_timeout": 40,
    "step_timeout": 41,
    "startup_timeout": 42,
    "user_cancel": 50,
    "worker_shutdown": 70,
}


@dataclass(frozen=True)
class ArbitrationResolution:
    job_status: str
    step_execution: str
    primary_code: str | None
    confidence: str
    cancel_disposition: str
    secondary_codes: tuple[str, ...]
    auto_requeue_allowed: bool
    publish_allowed: bool
    effective_stop_event_id: str | None
    release_write_lock_allowed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_status": self.job_status,
            "step_execution": self.step_execution,
            "primary_code": self.primary_code,
            "confidence": self.confidence,
            "cancel_disposition": self.cancel_disposition,
            "secondary_codes": list(self.secondary_codes),
            "auto_requeue_allowed": self.auto_requeue_allowed,
            "publish_allowed": self.publish_allowed,
            "effective_stop_event_id": self.effective_stop_event_id,
            "release_write_lock_allowed": self.release_write_lock_allowed,
        }


def _confirmed_native_fatal_signal(facts: Mapping[str, Any]) -> str | None:
    if facts.get("exit_kind") != "posix_child":
        return None
    sig = facts.get("signal_number")
    raw_rc = facts.get("raw_returncode")
    resolved_sig: int | None = None
    if isinstance(sig, int) and not isinstance(sig, bool) and sig > 0:
        resolved_sig = sig
    elif isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc < 0:
        resolved_sig = -raw_rc
    if resolved_sig is None:
        return None
    return FATAL_NATIVE_SIGNAL_CODES.get(resolved_sig)


def _confirmed_posix_signal_death(facts: Mapping[str, Any]) -> bool:
    if facts.get("exit_kind") != "posix_child":
        return False
    sig = facts.get("signal_number")
    if isinstance(sig, int) and not isinstance(sig, bool) and sig > 0:
        return True
    raw_rc = facts.get("raw_returncode")
    return isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc < 0


_MAX_SAFE_INT = 9007199254740991  # 2**53 - 1, matching TS Number.MAX_SAFE_INTEGER (P1-N02)


def _require_bool(mapping: Mapping[str, Any], key: str, context: str) -> bool:
    if key not in mapping:
        raise ValueError(f"{context}.{key} is required and must be a strict boolean")
    val = mapping[key]
    if type(val) is not bool:
        raise ValueError(f"{context}.{key} must be a strict boolean, got {type(val).__name__}")
    return val


def _require_non_negative_int(mapping: Mapping[str, Any], key: str, context: str) -> int:
    if key not in mapping:
        raise ValueError(f"{context}.{key} is required and must be a non-negative safe integer")
    val = mapping[key]
    if type(val) is not int or val < 0 or val > _MAX_SAFE_INT:
        raise ValueError(
            f"{context}.{key} must be a non-negative safe integer (0..{_MAX_SAFE_INT}), got {val!r}"
        )
    return val


def _validate_arbitration_inputs(
    execution_facts: Mapping[str, Any],
    stop_decisions: Sequence[Mapping[str, Any]],
    committed_results: Mapping[str, Any],
    resource_evidence: Mapping[str, Any],
) -> None:
    """Strict input validation shared identically with `@ecos/error-core/src/arbitration.ts`
    (P1-N02).
    """
    _require_non_negative_int(resource_evidence, "oom_kill_delta", "resource_evidence")
    for bkey in (
        "docker_oom_killed",
        "process_tree_isolated",
        "resource_domain_exclusive",
        "victim_identity_verified",
        "evidence_complete",
    ):
        _require_bool(resource_evidence, bkey, "resource_evidence")

    for bkey in ("all_required_committed", "current_step_committed"):
        _require_bool(committed_results, bkey, "committed_results")

    # P1-N02: Explicitly require raw_returncode, signal_number, and alive keys (matching TS
    # arbitration.ts 100%).
    if "raw_returncode" not in execution_facts:
        raise ValueError("Missing required execution_facts.raw_returncode")
    raw_rc = execution_facts["raw_returncode"]
    if raw_rc is not None and (type(raw_rc) is not int or abs(raw_rc) > _MAX_SAFE_INT):
        raise ValueError(f"execution_facts.raw_returncode must be safe int or None, got {raw_rc!r}")
    if "signal_number" not in execution_facts:
        raise ValueError("Missing required execution_facts.signal_number")
    sig = execution_facts["signal_number"]
    if sig is not None and (type(sig) is not int or sig <= 0 or sig > _MAX_SAFE_INT):
        raise ValueError(
            f"execution_facts.signal_number must be positive safe int or None, got {sig!r}"
        )
    if "alive" not in execution_facts:
        raise ValueError("Missing required execution_facts.alive")
    alive = execution_facts["alive"]
    if alive != "unknown" and type(alive) is not bool:
        raise ValueError(f"execution_facts.alive must be bool or 'unknown', got {alive!r}")
    for idx, stop in enumerate(stop_decisions):
        _require_non_negative_int(stop, "accepted_seq", f"stop_decisions[{idx}]")


def _confirmed_oom(resource: Mapping[str, Any]) -> bool:
    oom_delta = _require_non_negative_int(resource, "oom_kill_delta", "resource_evidence")
    docker_oom = _require_bool(resource, "docker_oom_killed", "resource_evidence")
    if not (oom_delta > 0 or docker_oom):
        return False
    if not _require_bool(resource, "evidence_complete", "resource_evidence"):
        return False
    return _require_bool(
        resource, "resource_domain_exclusive", "resource_evidence"
    ) or _require_bool(resource, "victim_identity_verified", "resource_evidence")


def _is_effective_stop(stop: Mapping[str, Any]) -> bool:
    return stop.get("dispatch_state") in {"effective", "blocked_remaining_steps"}


def _is_dispatched_or_effective(stop: Mapping[str, Any]) -> bool:
    return stop.get("dispatch_state") in {"sent", "effective", "blocked_remaining_steps"}


def _sort_stops(stops: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted(
        stops,
        key=lambda s: (int(s.get("accepted_seq", 0)), str(s.get("event_id", ""))),
    )


def _collect_secondary(
    sorted_stops: Sequence[Mapping[str, Any]],
    exclude_event_id: str | None,
    exclude_code: str | None,
) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for stop in sorted_stops:
        if stop.get("event_id") == exclude_event_id:
            continue
        if not _is_dispatched_or_effective(stop):
            continue
        code = STOP_REASON_CODE.get(str(stop.get("reason", "")))
        if not code or code == exclude_code or code in seen:
            continue
        seen.add(code)
        result.append(code)
    return tuple(result)


def resolve_attempt_outcome(
    execution_facts: Mapping[str, Any],
    stop_decisions: Sequence[Mapping[str, Any]],
    committed_results: Mapping[str, Any],
    resource_evidence: Mapping[str, Any],
    *,
    policy_version: str = "v1",
) -> ArbitrationResolution:
    """Pure, deterministic, permutation-invariant ADR-D5 outcome resolver."""
    _ = policy_version
    _validate_arbitration_inputs(
        execution_facts, stop_decisions, committed_results, resource_evidence
    )
    sorted_stops = _sort_stops(stop_decisions)
    has_user_cancel = any(s.get("reason") == "user_cancel" for s in sorted_stops)

    # Level 1.1: Already TERMINAL_COMMITTED -> immutable freeze.
    committed_terminal = execution_facts.get("terminal_committed")
    if isinstance(committed_terminal, ArbitrationResolution):
        return committed_terminal
    if isinstance(committed_terminal, Mapping):
        return ArbitrationResolution(
            job_status=str(committed_terminal["job_status"]),
            step_execution=str(committed_terminal["step_execution"]),
            primary_code=committed_terminal.get("primary_code"),
            confidence=str(committed_terminal["confidence"]),
            cancel_disposition=str(committed_terminal["cancel_disposition"]),
            secondary_codes=tuple(committed_terminal.get("secondary_codes", ())),
            auto_requeue_allowed=bool(committed_terminal["auto_requeue_allowed"]),
            publish_allowed=bool(committed_terminal["publish_allowed"]),
            effective_stop_event_id=committed_terminal.get("effective_stop_event_id"),
            release_write_lock_allowed=bool(committed_terminal["release_write_lock_allowed"]),
        )

    # Level 1.2 & 1.3: Fencing mismatch or alive/unknown -> RECONCILING, keep write lock.
    alive = execution_facts.get("alive")
    if bool(execution_facts.get("fencing_mismatch")) or alive is True or alive == "unknown":
        return ArbitrationResolution(
            job_status="reconciling",
            step_execution="interrupted",
            primary_code=None,
            confidence="unknown",
            cancel_disposition="none",
            secondary_codes=(),
            auto_requeue_allowed=False,
            publish_allowed=False,
            effective_stop_event_id=None,
            release_write_lock_allowed=False,
        )

    # Level 1.4: All required steps legitimately committed.
    if bool(committed_results.get("all_required_committed", False)):
        return ArbitrationResolution(
            job_status="succeeded",
            step_execution="completed",
            primary_code=None,
            confidence="confirmed",
            cancel_disposition="late_after_commit" if has_user_cancel else "none",
            secondary_codes=(),
            auto_requeue_allowed=False,
            publish_allowed=True,
            effective_stop_event_id=None,
            release_write_lock_allowed=True,
        )

    # Level 2 · Priority 10: Confirmed OOM kill.
    if _confirmed_oom(resource_evidence):
        primary_code = "resource.oom_killed"
        return ArbitrationResolution(
            job_status="oom_killed",
            step_execution="crashed" if bool(execution_facts.get("step_bound")) else "interrupted",
            primary_code=primary_code,
            confidence="confirmed",
            cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
            secondary_codes=_collect_secondary(sorted_stops, None, primary_code),
            auto_requeue_allowed=False,
            publish_allowed=False,
            effective_stop_event_id=None,
            release_write_lock_allowed=True,
        )

    # Level 2 · Priority 20: Confirmed independent native fatal signal.
    fatal_code = _confirmed_native_fatal_signal(execution_facts)
    if fatal_code is not None:
        return ArbitrationResolution(
            job_status="failed",
            step_execution="crashed",
            primary_code=fatal_code,
            confidence="confirmed",
            cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
            secondary_codes=_collect_secondary(sorted_stops, None, fatal_code),
            auto_requeue_allowed=False,
            publish_allowed=False,
            effective_stop_event_id=None,
            release_write_lock_allowed=True,
        )

    # Level 2 · Causal effective stop selection (earliest accepted_seq causally first).
    effective_stops = [s for s in sorted_stops if _is_effective_stop(s)]
    chosen_stop: Mapping[str, Any] | None = None
    if effective_stops:
        chosen_stop = sorted(
            effective_stops,
            key=lambda s: (
                int(s.get("accepted_seq", 0)),
                STOP_CONFLICT_PRIORITY.get(str(s.get("reason", "")), 99),
                str(s.get("event_id", "")),
            ),
        )[0]
    else:
        raw_rc = execution_facts.get("raw_returncode")
        sig = execution_facts.get("signal_number")
        terminated_abnormally = (raw_rc != 0) or (
            isinstance(sig, int) and not isinstance(sig, bool) and sig > 0
        )
        dispatched = [s for s in sorted_stops if s.get("dispatch_state") == "sent"]
        if terminated_abnormally and dispatched:
            chosen_stop = sorted(
                dispatched,
                key=lambda s: (
                    STOP_CONFLICT_PRIORITY.get(str(s.get("reason", "")), 99),
                    int(s.get("accepted_seq", 0)),
                    str(s.get("event_id", "")),
                ),
            )[0]

    current_step_committed = bool(committed_results.get("current_step_committed", False))

    if chosen_stop is not None:
        reason = str(chosen_stop.get("reason", ""))
        event_id = str(chosen_stop.get("event_id", ""))
        primary_code = STOP_REASON_CODE.get(reason, "worker.interrupted")
        secondary = _collect_secondary(sorted_stops, event_id, primary_code)

        if reason == "host_protection":
            return ArbitrationResolution(
                job_status="failed",
                step_execution="completed" if current_step_committed else "interrupted",
                primary_code=primary_code,
                confidence="confirmed",
                cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
                secondary_codes=secondary,
                auto_requeue_allowed=not has_user_cancel,
                publish_allowed=current_step_committed,
                effective_stop_event_id=event_id,
                release_write_lock_allowed=True,
            )

        if reason in {"job_timeout", "step_timeout", "startup_timeout"}:
            return ArbitrationResolution(
                job_status="timeout",
                step_execution="completed" if current_step_committed else "timed_out",
                primary_code=primary_code,
                confidence="confirmed",
                cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
                secondary_codes=secondary,
                auto_requeue_allowed=False,
                publish_allowed=current_step_committed,
                effective_stop_event_id=event_id,
                release_write_lock_allowed=True,
            )

        if reason == "user_cancel":
            return ArbitrationResolution(
                job_status="cancelled",
                step_execution="completed" if current_step_committed else "cancelled",
                primary_code=primary_code,
                confidence="confirmed",
                cancel_disposition="effective",
                secondary_codes=secondary,
                auto_requeue_allowed=False,
                publish_allowed=current_step_committed,
                effective_stop_event_id=event_id,
                release_write_lock_allowed=True,
            )

        return ArbitrationResolution(
            job_status="failed",
            step_execution="completed" if current_step_committed else "interrupted",
            primary_code=primary_code,
            confidence="confirmed",
            cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
            secondary_codes=secondary,
            auto_requeue_allowed=not has_user_cancel,
            publish_allowed=current_step_committed,
            effective_stop_event_id=event_id,
            release_write_lock_allowed=True,
        )

    # Level 2 · Priority 60: Confirmed domain / tool / artifact failure.
    domain_code = execution_facts.get("domain_failure_code")
    if isinstance(domain_code, str) and domain_code:
        return ArbitrationResolution(
            job_status="failed",
            step_execution="completed" if execution_facts.get("raw_returncode") == 0 else "failed",
            primary_code=domain_code,
            confidence=str(execution_facts.get("domain_failure_confidence") or "confirmed"),
            cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
            secondary_codes=_collect_secondary(sorted_stops, None, domain_code),
            auto_requeue_allowed=False,
            publish_allowed=False,
            effective_stop_event_id=None,
            release_write_lock_allowed=True,
        )

    structured_status = execution_facts.get("structured_tool_result_status")
    if structured_status == "missing":
        return ArbitrationResolution(
            job_status="failed",
            step_execution="failed",
            primary_code="tool.protocol_violation",
            confidence="confirmed",
            cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
            secondary_codes=(),
            auto_requeue_allowed=False,
            publish_allowed=False,
            effective_stop_event_id=None,
            release_write_lock_allowed=True,
        )

    if structured_status in {"invalid", "mismatch"}:
        return ArbitrationResolution(
            job_status="failed",
            step_execution="failed",
            primary_code="diagnostic.contract_invalid",
            confidence="confirmed",
            cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
            secondary_codes=(),
            auto_requeue_allowed=False,
            publish_allowed=False,
            effective_stop_event_id=None,
            release_write_lock_allowed=True,
        )

    # Level 2 · Priority 70: Unattributed kill or interruption.
    if _confirmed_posix_signal_death(execution_facts):
        return ArbitrationResolution(
            job_status="failed",
            step_execution="crashed",
            primary_code="step.killed",
            confidence="unknown",
            cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
            secondary_codes=(),
            auto_requeue_allowed=False,
            publish_allowed=False,
            effective_stop_event_id=None,
            release_write_lock_allowed=True,
        )

    raw_rc = execution_facts.get("raw_returncode")
    if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc != 0:
        return ArbitrationResolution(
            job_status="failed",
            step_execution="failed",
            primary_code="tool.unclassified_failure",
            confidence="unknown",
            cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
            secondary_codes=(),
            auto_requeue_allowed=False,
            publish_allowed=False,
            effective_stop_event_id=None,
            release_write_lock_allowed=True,
        )

    return ArbitrationResolution(
        job_status="failed",
        step_execution="interrupted",
        primary_code="worker.interrupted",
        confidence="unknown",
        cancel_disposition="overtaken_by_failure" if has_user_cancel else "none",
        secondary_codes=(),
        auto_requeue_allowed=False,
        publish_allowed=False,
        effective_stop_event_id=None,
        release_write_lock_allowed=True,
    )
