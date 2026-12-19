"""Child termination sanitization, deterministic merging, and worker ContextVar scoping.

Extracted from ``chipcompiler.tools.protocol`` to keep modules cohesive and under 700 lines.
Re-exported by ``chipcompiler.tools.protocol`` for full backwards API compatibility.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeGuard, cast

_ACTIVE_CHILD_TERMINATIONS: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "_ACTIVE_CHILD_TERMINATIONS", default=None
)
_ACTIVE_ATTEMPT_ID: ContextVar[str | None] = ContextVar("_ACTIVE_ATTEMPT_ID", default=None)
_ACTIVE_UPSTREAM_GENERATIONS: ContextVar[Mapping[str, str] | None] = ContextVar(
    "_ACTIVE_UPSTREAM_GENERATIONS", default=None
)
_IN_STEP_WORKER: ContextVar[bool] = ContextVar("_IN_STEP_WORKER", default=False)

MAX_SAFE_INT = 9_007_199_254_740_991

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
_FATAL_NATIVE_SIGNALS = frozenset({4, 6, 7, 8, 11})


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
    ev_map = cast("Mapping[str, Any]", ev)
    rt = ev_map.get("runtime_identity")
    rt_map = cast("Mapping[str, Any]", rt) if isinstance(rt, Mapping) else None

    ev_att = ev_map.get("attempt_id")
    rt_att = rt_map.get("attempt_id") if rt_map is not None else None
    norm_ev_att = ev_att if isinstance(ev_att, str) and ev_att else None
    norm_rt_att = rt_att if isinstance(rt_att, str) and rt_att else None
    if norm_ev_att is not None and norm_rt_att is not None and norm_ev_att != norm_rt_att:
        return False
    resolved_att = norm_ev_att or norm_rt_att
    if attempt_id and resolved_att is not None and resolved_att != attempt_id:
        return False

    ev_inv = ev_map.get("invocation_id")
    rt_inv = rt_map.get("invocation_id") if rt_map is not None else None
    norm_ev_inv = ev_inv if isinstance(ev_inv, str) and ev_inv else None
    norm_rt_inv = rt_inv if isinstance(rt_inv, str) and rt_inv else None
    if norm_ev_inv is not None and norm_rt_inv is not None and norm_ev_inv != norm_rt_inv:
        return False
    resolved_inv = norm_ev_inv or norm_rt_inv
    return not (invocation_id and resolved_inv is not None and resolved_inv != invocation_id)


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
    foreign stop events, normalize nested ``observed_exit``, and clear dangling
    ``effective_stop_event_id`` references (R10-09 / R10-10 / R12-01).
    """
    if not isinstance(raw_term, Mapping):
        return None
    term_map = cast("Mapping[str, Any]", raw_term)
    top_att = term_map.get("attempt_id")
    rt = term_map.get("runtime_identity")
    rt_map = cast("Mapping[str, Any]", rt) if isinstance(rt, Mapping) else None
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

    top_inv = term_map.get("invocation_id")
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

    # R14-F11: Promote nested runtime_identity.tool_id to top-level tool_id and reject mismatches.
    top_tool = term_map.get("tool_id")
    rt_tool = rt_map.get("tool_id") if rt_map is not None else None
    norm_top_tool = top_tool if isinstance(top_tool, str) and top_tool else None
    norm_rt_tool = rt_tool if isinstance(rt_tool, str) and rt_tool else None
    if norm_top_tool is not None and norm_rt_tool is not None and norm_top_tool != norm_rt_tool:
        return None
    effective_tool = norm_top_tool or norm_rt_tool

    cleaned: dict[str, Any] = dict(term_map)
    if resolved_att is not None:
        cleaned["attempt_id"] = resolved_att
    if effective_inv is not None:
        cleaned["invocation_id"] = effective_inv
    if effective_tool is not None:
        cleaned["tool_id"] = effective_tool

    if "accepted_seq" in cleaned and not is_valid_nonneg_safe_int(cleaned["accepted_seq"]):
        cleaned.pop("accepted_seq", None)

    raw_stops = cleaned.get("stop_events")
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
        cleaned["stop_events"] = scoped_stops

    if "timed_out" in cleaned:
        cleaned["timed_out"] = cleaned.get("timed_out") is True
    if "effective_stop_event_id" in cleaned:
        raw_eff_id = cleaned.get("effective_stop_event_id")
        if not (isinstance(raw_eff_id, str) and raw_eff_id and raw_eff_id in kept_ev_ids):
            cleaned["effective_stop_event_id"] = None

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
        raw_map = cast("Mapping[str, Any]", raw)
        ev_id = str(raw_map.get("event_id") or "")
        if not ev_id:
            continue
        cand = _canonicalize_aux_mapping(raw_map)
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
            updated = _merge_aux_mapping(cur, cand)
            updated["dispatch_state"] = cand.get("dispatch_state")
            merged[ev_id] = updated
        elif cand_rank < cur_rank:
            updated = _merge_aux_mapping(cur, cand)
            updated["dispatch_state"] = cur.get("dispatch_state")
            merged[ev_id] = updated
        else:
            updated = _merge_aux_mapping(cur, cand)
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
        merged[ev_id] = _canonicalize_aux_mapping(updated)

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
    """Sanitize and deterministically merge duplicate child termination entries (R13-13 / R15-08).

    Entries carrying a non-empty ``invocation_id`` share one identity key
    ``("inv", attempt_id, invocation_id, tool_id)`` so partial and nested representations of the
    same invocation collapse into ONE order-independent canonical record.
    """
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
        item = _canonicalize_merged_record(item)
        inv_id = item.get("invocation_id")
        if isinstance(inv_id, str) and inv_id:
            key: tuple[Any, ...] = ("inv", item.get("attempt_id"), inv_id, item.get("tool_id"))
        else:
            key = (
                "anon",
                item.get("attempt_id"),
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
            if isinstance(item.get("observed_exit"), Mapping) or isinstance(
                existing.get("observed_exit"), Mapping
            ):
                cur_obs = existing.get("observed_exit")
                new_obs = item.get("observed_exit")
                merged_obs = _merge_aux_mapping(
                    cur_obs if isinstance(cur_obs, Mapping) else None,
                    new_obs if isinstance(new_obs, Mapping) else None,
                )
                if merged_rc is not None:
                    merged_obs["raw_returncode"] = merged_rc
                    if merged_sig is not None:
                        merged_obs["signal_number"] = merged_sig
                    else:
                        merged_obs.pop("signal_number", None)
                if merged_obs:
                    existing["observed_exit"] = merged_obs
                else:
                    existing.pop("observed_exit", None)
            new_stops = item.get("stop_events")
            if isinstance(new_stops, list) and new_stops:
                existing["stop_events"] = _merge_stop_events(
                    existing.get("stop_events") or (), new_stops
                )
            # R14-F11 / R15-08: Commutative merge for all auxiliary fields after symmetric
            # canonicalization of absent/null/empty representations.
            _managed_keys = {
                "attempt_id",
                "invocation_id",
                "tool_id",
                "timed_out",
                "accepted_seq",
                "effective_stop_event_id",
                "domain_failure_code",
                "domain_failure_confidence",
                "tool_result_status",
                "raw_returncode",
                "signal_number",
                "observed_exit",
                "stop_events",
            }
            for extra_k in sorted((set(existing.keys()) | set(item.keys())) - _managed_keys):
                cur_v = existing.get(extra_k)
                new_v = item.get(extra_k)
                if extra_k == "evidence_complete":
                    if cur_v is False or new_v is False:
                        existing[extra_k] = False
                    elif cur_v is True or new_v is True:
                        existing[extra_k] = True
                elif isinstance(cur_v, Mapping) and isinstance(new_v, Mapping):
                    merged_map = _merge_aux_mapping(cur_v, new_v)
                    if merged_map:
                        existing[extra_k] = merged_map
                    else:
                        existing.pop(extra_k, None)
                elif (cur_v is None and new_v is not None) or (
                    cur_v is not None
                    and new_v is not None
                    and cur_v != new_v
                    and _canonical_value_key(new_v) < _canonical_value_key(cur_v)
                ):
                    existing[extra_k] = new_v
            by_key[key] = _canonicalize_merged_record(existing)
    return [by_key[k] for k in ordered_keys]


def _canonical_value_key(value: Any) -> str:
    import json

    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _canonicalize_aux_mapping(mapping: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively strip ``None`` keys, empty nested dicts, and empty lists deterministically."""
    out: dict[str, Any] = {}
    for k in sorted(mapping.keys()):
        v = mapping[k]
        if v is None:
            continue
        if isinstance(v, Mapping):
            nested = _canonicalize_aux_mapping(cast("Mapping[str, Any]", v))
            if nested:
                out[k] = nested
            continue
        if isinstance(v, list):
            if not v:
                continue
            out[k] = [
                _canonicalize_aux_mapping(cast("Mapping[str, Any]", elem))
                if isinstance(elem, Mapping)
                else elem
                for elem in v
            ]
            continue
        out[k] = v
    return out


def _canonicalize_merged_record(rec: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize absent, ``None``, and empty fields symmetrically for merge (R15-08)."""
    out: dict[str, Any] = {}
    raw_rc = rec.get("raw_returncode")
    has_int_rc = type(raw_rc) is int
    for k in sorted(rec.keys()):
        v = rec[k]
        if k == "timed_out":
            continue
        if k == "raw_returncode":
            if has_int_rc:
                out[k] = raw_rc
            continue
        if k == "signal_number":
            if has_int_rc:
                out[k] = v if (type(v) is int and v > 0) else None
            continue
        if k == "stop_events":
            if isinstance(v, list) and v:
                out[k] = [
                    _canonicalize_aux_mapping(cast("Mapping[str, Any]", ev))
                    if isinstance(ev, Mapping)
                    else ev
                    for ev in v
                ]
            continue
        if k in {"tool_result_status", "domain_failure_code", "effective_stop_event_id"}:
            if isinstance(v, str) and v:
                out[k] = v
            continue
        if k == "domain_failure_confidence":
            if isinstance(rec.get("domain_failure_code"), str) and rec.get("domain_failure_code"):
                out[k] = normalize_confidence(v)
            continue
        if v is None:
            continue
        if isinstance(v, Mapping):
            nested = _canonicalize_aux_mapping(cast("Mapping[str, Any]", v))
            if nested:
                out[k] = nested
            continue
        if isinstance(v, list):
            if v:
                out[k] = [
                    _canonicalize_aux_mapping(cast("Mapping[str, Any]", elem))
                    if isinstance(elem, Mapping)
                    else elem
                    for elem in v
                ]
            continue
        out[k] = v
    out["timed_out"] = rec.get("timed_out") is True
    return dict(sorted(out.items()))


def _merge_aux_mapping(
    cur: Mapping[str, Any] | None, new: Mapping[str, Any] | None
) -> dict[str, Any]:
    cur_c = _canonicalize_aux_mapping(cur) if cur is not None else {}
    new_c = _canonicalize_aux_mapping(new) if new is not None else {}
    out: dict[str, Any] = {}
    for k in sorted(set(cur_c.keys()) | set(new_c.keys())):
        cv = cur_c.get(k)
        nv = new_c.get(k)
        if isinstance(cv, Mapping) and isinstance(nv, Mapping):
            merged_sub = _merge_aux_mapping(
                cast("Mapping[str, Any]", cv), cast("Mapping[str, Any]", nv)
            )
            if merged_sub:
                out[k] = merged_sub
        elif cv is None and nv is not None:
            out[k] = nv
        elif nv is None and cv is not None:
            out[k] = cv
        elif cv is not None and nv is not None:
            out[k] = (
                nv if (cv != nv and _canonical_value_key(nv) < _canonical_value_key(cv)) else cv
            )
    return out


@contextmanager
def child_termination_collector() -> Iterator[list[dict[str, Any]]]:
    """Collect per-invocation child waitpid terminations without mutating frozen WorkspaceStep."""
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
