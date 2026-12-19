"""Symmetric canonicalization and recursive mapping merge for termination records (R15-08 / R16-05).

Extracted from ``chipcompiler.tools.termination_records`` to keep modules cohesive and < 700 L.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, cast

_TOOL_RESULT_STATUS_RANK: dict[str, int] = {
    "not_expected": 0,
    "ok": 1,
    "failed": 2,
    "missing": 3,
    "mismatch": 4,
    "invalid": 5,
}
_CONFIDENCE_RANK: dict[str, int] = {"confirmed": 0, "likely": 1, "unknown": 2}


def normalize_confidence(raw: object) -> str:
    """Normalize optional/unknown confidence labels deterministically to canonical values."""
    if isinstance(raw, str) and raw in _CONFIDENCE_RANK:
        return raw
    return "unknown"


def canonical_value_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def canonicalize_aux_mapping(mapping: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively strip ``None``, empty strings, empty dicts, and empty lists (R16-05)."""
    out: dict[str, Any] = {}
    for k in sorted(mapping.keys()):
        v = mapping[k]
        if v is None or v == "":
            continue
        if isinstance(v, Mapping):
            nested = canonicalize_aux_mapping(cast("Mapping[str, Any]", v))
            if nested:
                out[k] = nested
            continue
        if isinstance(v, list):
            if v:
                out[k] = [
                    canonicalize_aux_mapping(cast("Mapping[str, Any]", elem))
                    if isinstance(elem, Mapping)
                    else elem
                    for elem in v
                ]
            continue
        out[k] = v
    return out


def canonicalize_merged_record(rec: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize absent, null, empty, and unsupported fields symmetrically (R15-08 / R16-05)."""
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
                    canonicalize_aux_mapping(cast("Mapping[str, Any]", ev))
                    if isinstance(ev, Mapping)
                    else ev
                    for ev in v
                ]
            continue
        if k == "tool_result_status":
            if isinstance(v, str) and v in _TOOL_RESULT_STATUS_RANK:
                out[k] = v
            continue
        if k in {
            "attempt_id",
            "invocation_id",
            "tool_id",
            "domain_failure_code",
            "effective_stop_event_id",
        }:
            if isinstance(v, str) and v:
                out[k] = v
            continue
        if k == "domain_failure_confidence":
            if isinstance(rec.get("domain_failure_code"), str) and rec.get("domain_failure_code"):
                out[k] = normalize_confidence(v)
            continue
        if v is None or v == "":
            continue
        if isinstance(v, Mapping):
            nested = canonicalize_aux_mapping(cast("Mapping[str, Any]", v))
            if nested:
                out[k] = nested
            continue
        if isinstance(v, list):
            if v:
                out[k] = [
                    canonicalize_aux_mapping(cast("Mapping[str, Any]", elem))
                    if isinstance(elem, Mapping)
                    else elem
                    for elem in v
                ]
            continue
        out[k] = v
    out["timed_out"] = rec.get("timed_out") is True
    return dict(sorted(out.items()))


def merge_aux_mapping(
    cur: Mapping[str, Any] | None, new: Mapping[str, Any] | None
) -> dict[str, Any]:
    cur_c = canonicalize_aux_mapping(cur) if cur is not None else {}
    new_c = canonicalize_aux_mapping(new) if new is not None else {}
    out: dict[str, Any] = {}
    for k in sorted(set(cur_c.keys()) | set(new_c.keys())):
        cv = cur_c.get(k)
        nv = new_c.get(k)
        if isinstance(cv, Mapping) and isinstance(nv, Mapping):
            merged_sub = merge_aux_mapping(
                cast("Mapping[str, Any]", cv), cast("Mapping[str, Any]", nv)
            )
            if merged_sub:
                out[k] = merged_sub
        elif cv is None and nv is not None:
            out[k] = nv
        elif nv is None and cv is not None:
            out[k] = cv
        elif cv is not None and nv is not None:
            out[k] = nv if (cv != nv and canonical_value_key(nv) < canonical_value_key(cv)) else cv
    return out
