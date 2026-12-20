"""ADR-D5 worker arbitration and attempt-scoped termination/diagnostic filtering.

Extracted from ``chipcompiler.engine.step.process`` to keep modules cohesive and under 700 lines.
Re-exported by ``chipcompiler.engine.step.process`` for backwards API compatibility.
"""

from collections.abc import Mapping
from typing import cast


def _diagnostic_matches_attempt(diag: Mapping[str, object], attempt_id: str) -> bool:
    """Reject any nested diagnostic bound to a foreign attempt_id (F05 / R6-01)."""
    top_att = diag.get("attempt_id")
    if isinstance(top_att, str) and top_att and top_att != attempt_id:
        return False
    corr = diag.get("correlation")
    if isinstance(corr, Mapping):
        corr_att = cast("Mapping[str, object]", corr).get("attempt_id")
        if isinstance(corr_att, str) and corr_att and corr_att != attempt_id:
            return False
    return True


def _stop_event_matches_attempt(
    ev: object,
    attempt_id: str,
    *,
    invocation_id: str | None = None,
) -> bool:
    """Reject any stop event explicitly bound to a foreign attempt_id or invocation_id (R10-09)."""
    from chipcompiler.runtime.protocol.termination import stop_event_matches_scope

    return stop_event_matches_scope(ev, attempt_id=attempt_id, invocation_id=invocation_id)


def _sanitize_termination_record(
    raw_term: object,
    *,
    attempt_id: str,
    expected_invocation_id: str | None = None,
    allow_untagged_attempt: bool = False,
) -> dict[str, object] | None:
    """Apply the runtime termination sanitizer to the requested attempt."""
    from chipcompiler.runtime.protocol.termination import sanitize_termination_record

    return sanitize_termination_record(
        raw_term,
        attempt_id=attempt_id,
        expected_invocation_id=expected_invocation_id,
        allow_untagged_attempt=allow_untagged_attempt,
    )


def _attach_d5_arbitration(
    resource_observation: dict | None,
    *,
    attempt_id: str,
    returncode: int | None,
    step_committed: bool,
    cancelled: bool = False,
    child_terminations: list[dict] | None = None,
    diagnostics: tuple[dict[str, object], ...] | list[dict[str, object]] = (),
) -> dict:
    """Compute authoritative ADR-D5 arbitration outcome for a step worker execution."""
    from chipcompiler.engine.step.arbitration import resolve_attempt_outcome
    from chipcompiler.runtime.protocol.canonical import (
        _CONFIDENCE_RANK,
        _TOOL_RESULT_STATUS_RANK,
        normalize_confidence,
    )
    from chipcompiler.runtime.protocol.termination import (
        MAX_SAFE_INT,
        _merge_stop_events,
        is_valid_nonneg_safe_int,
        normalize_termination_exit,
    )

    obs = dict(resource_observation or {})
    sanitized_terms: list[dict[str, object]] = []
    for raw_term in child_terminations or ():
        clean_term = _sanitize_termination_record(raw_term, attempt_id=attempt_id)
        if clean_term is not None:
            sanitized_terms.append(clean_term)
    scoped_terms: list[dict[str, object]] = sorted(
        sanitized_terms,
        key=lambda t: (
            str(t.get("invocation_id") or ""),
            str(t.get("tool_id") or ""),
            t["raw_returncode"]
            if isinstance(t.get("raw_returncode"), int)
            and not isinstance(t.get("raw_returncode"), bool)
            else 0,
            str(t.get("effective_stop_event_id") or ""),
        ),
    )

    stop_decisions: list[dict] = (
        [
            {
                "event_id": f"stop_cancel_{attempt_id}",
                "reason": "user_cancel",
                "accepted_seq": 1,
                "dispatch_state": "sent",
            }
        ]
        if cancelled
        else []
    )
    domain_candidates: list[tuple[int, str, str]] = []
    structured_tool_result_status: str | None = None
    candidate_rcs: list[int] = []
    if isinstance(returncode, int) and not isinstance(returncode, bool):
        candidate_rcs.append(returncode)

    for term in scoped_terms:
        raw_stops = term.get("stop_events")
        if isinstance(raw_stops, list):
            stop_decisions = _merge_stop_events(stop_decisions, raw_stops)

    implicit_timeout_ids: set[str] = set()
    implicit_timeout_explicit_seq: dict[str, int] = {}
    for term in scoped_terms:
        if term.get("timed_out") is True:
            inv_id = str(term.get("invocation_id") or "inv")
            ev_id = str(term.get("effective_stop_event_id") or f"stop_timeout_{inv_id}")
            implicit_timeout_ids.add(ev_id)
            term_seq = term.get("accepted_seq")
            if is_valid_nonneg_safe_int(term_seq):
                assert isinstance(term_seq, int)
                prev_seq = implicit_timeout_explicit_seq.get(ev_id)
                implicit_timeout_explicit_seq[ev_id] = (
                    term_seq if prev_seq is None else min(prev_seq, term_seq)
                )

    max_known_seq = 0
    for ev in stop_decisions:
        ev_seq = ev.get("accepted_seq")
        if is_valid_nonneg_safe_int(ev_seq):
            assert isinstance(ev_seq, int)
            if ev_seq > max_known_seq:
                max_known_seq = ev_seq
    for seq_val in implicit_timeout_explicit_seq.values():
        if seq_val > max_known_seq:
            max_known_seq = seq_val

    for ev_id in sorted(implicit_timeout_ids):
        explicit_term_seq = implicit_timeout_explicit_seq.get(ev_id)
        existing_ev = next((s for s in stop_decisions if s.get("event_id") == ev_id), None)
        raw_existing_seq = existing_ev.get("accepted_seq") if existing_ev is not None else None
        existing_seq: int | None = (
            raw_existing_seq if is_valid_nonneg_safe_int(raw_existing_seq) else None
        )
        if existing_seq is not None and explicit_term_seq is not None:
            upgrade_seq = min(existing_seq, explicit_term_seq)
        elif existing_seq is not None:
            upgrade_seq = existing_seq
        elif explicit_term_seq is not None:
            upgrade_seq = explicit_term_seq
        else:
            if max_known_seq < MAX_SAFE_INT:
                max_known_seq += 1
            upgrade_seq = max_known_seq
        raw_existing_reason = existing_ev.get("reason") if existing_ev is not None else None
        existing_reason = (
            raw_existing_reason
            if isinstance(raw_existing_reason, str) and raw_existing_reason
            else "step_timeout"
        )
        stop_decisions = _merge_stop_events(
            stop_decisions,
            [
                {
                    "event_id": ev_id,
                    "reason": existing_reason,
                    "accepted_seq": upgrade_seq,
                    "dispatch_state": "effective",
                }
            ],
        )

    for ev in sorted(stop_decisions, key=lambda s: str(s.get("event_id") or "")):
        if not is_valid_nonneg_safe_int(ev.get("accepted_seq")):
            if max_known_seq < MAX_SAFE_INT:
                max_known_seq += 1
            ev["accepted_seq"] = max_known_seq

    for term in scoped_terms:
        raw_code = term.get("domain_failure_code")
        if isinstance(raw_code, str) and raw_code:
            cand_conf = normalize_confidence(term.get("domain_failure_confidence"))
            domain_candidates.append((_CONFIDENCE_RANK[cand_conf], raw_code, cand_conf))
        tr_status = term.get("tool_result_status")
        if (
            isinstance(tr_status, str)
            and tr_status in {"ok", "failed", "missing", "invalid", "mismatch"}
            and _TOOL_RESULT_STATUS_RANK.get(tr_status, -1)
            > _TOOL_RESULT_STATUS_RANK.get(structured_tool_result_status or "", -1)
        ):
            structured_tool_result_status = tr_status
        term_rc, _ = normalize_termination_exit(term)
        # Retain cleanup signals for inspection without attributing a sibling's
        # forced shutdown to the initiating corner.
        if term.get("sibling_cancelled") is True and term_rc in (-15, -9):
            continue
        if term_rc is not None:
            candidate_rcs.append(term_rc)

    for diag in diagnostics or ():
        if isinstance(diag, dict) and _diagnostic_matches_attempt(diag, attempt_id):
            diag_code = diag.get("code")
            if isinstance(diag_code, str) and diag_code:
                cand_conf = normalize_confidence(diag.get("confidence"))
                domain_candidates.append((_CONFIDENCE_RANK[cand_conf], diag_code, cand_conf))

    domain_failure_code: str | None = None
    domain_failure_confidence: str | None = None
    if domain_candidates:
        _, domain_failure_code, domain_failure_confidence = min(
            domain_candidates, key=lambda item: (item[0], item[1], item[2])
        )

    fatal_native_signals = {4, 6, 7, 8, 11}

    def _rc_rank(rc: int) -> tuple[int, int]:
        if rc < 0:
            sig = -rc
            if sig in fatal_native_signals:
                return (0, sig)
            return (1, sig)
        if rc != 0:
            return (2, rc)
        return (3, 0)

    effective_rc = min(candidate_rcs, key=_rc_rank) if candidate_rcs else returncode
    sig_num = -effective_rc if isinstance(effective_rc, int) and effective_rc < 0 else None
    raw_delta = obs.get("oom_kill_delta")
    if raw_delta is None and "cgroup_oom_kill_delta" in obs:
        raw_delta = obs.get("cgroup_oom_kill_delta")
    oom_delta = (
        raw_delta
        if isinstance(raw_delta, int)
        and not isinstance(raw_delta, bool)
        and 0 <= raw_delta <= 9007199254740991
        else 0
    )
    exclusive = bool(
        obs.get("resource_domain_exclusive")
        if "resource_domain_exclusive" in obs
        else obs.get("cgroup_isolated", False)
    )
    tree_isolated = bool(obs.get("process_tree_isolated", False))
    victim_verified = bool(obs.get("victim_identity_verified", False))
    evidence_complete = bool(obs.get("evidence_complete", False))

    exec_facts: dict[str, object] = {
        "attempt_id": attempt_id,
        "alive": False,
        "exit_kind": "posix_child",
        "raw_returncode": effective_rc,
        "signal_number": sig_num,
        "step_bound": True,
    }
    if domain_failure_code is not None:
        exec_facts["domain_failure_code"] = domain_failure_code
    if domain_failure_confidence is not None:
        exec_facts["domain_failure_confidence"] = domain_failure_confidence
    if structured_tool_result_status is not None:
        exec_facts["structured_tool_result_status"] = structured_tool_result_status
    arb = resolve_attempt_outcome(
        exec_facts,
        stop_decisions,
        {
            "all_required_committed": step_committed,
            "current_step_committed": step_committed,
        },
        {
            "oom_kill_delta": oom_delta,
            "docker_oom_killed": False,
            "process_tree_isolated": tree_isolated,
            "resource_domain_exclusive": exclusive,
            "victim_identity_verified": victim_verified,
            "evidence_complete": evidence_complete,
        },
    )
    obs["arbitration"] = arb.to_dict()
    obs["raw_returncode"] = effective_rc
    obs["signal_number"] = sig_num
    if scoped_terms:
        obs["child_terminations"] = scoped_terms
    return obs
