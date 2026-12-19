"""ADR-D6 Deterministic Root-Cause Ranker respecting D5 final precedence.

Matches `@ecos/error-core/src/ranking.ts` identically across Python and TypeScript.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

SCOPE_RANK: dict[str, int] = {
    "invocation": 10,
    "tool": 20,
    "step": 30,
    "artifact": 40,
    "flow": 50,
    "workspace": 60,
    "project": 70,
    "environment": 80,
}

SEVERITY_RANK: dict[str, int] = {
    "blocker": 10,
    "error": 20,
    "warning": 30,
    "info": 40,
    "notice": 40,
}

CONFIDENCE_RANK: dict[str, int] = {
    "confirmed": 10,
    "likely": 20,
    "unknown": 30,
}

_D5_FATAL_CODES = frozenset(
    {
        "resource.oom_killed",
        "tool.segfault",
        "tool.abort",
        "tool.bus_error",
        "tool.floating_point_exception",
        "tool.illegal_instruction",
    }
)


@dataclass(frozen=True)
class RankedDiagnostics:
    primary: Mapping[str, Any] | None
    ranked: tuple[Mapping[str, Any], ...]
    independent_roots: tuple[Mapping[str, Any], ...]
    rejected_cross_attempt: tuple[Mapping[str, Any], ...]


def _source_priority(record: Mapping[str, Any]) -> int:
    origin = record.get("origin")
    if origin == "native":
        return 10
    if origin == "runtime_fact":
        return 20
    return 30


def rank_diagnostics(
    records: Sequence[Mapping[str, Any]],
    *,
    attempt_id: str | None = None,
    d5_primary_code: str | None = None,
    flow_topology_order: Sequence[str] = (),
) -> RankedDiagnostics:
    """Rank same-attempt DiagnosticRecords while strictly obeying D5 final precedence."""
    eligible: list[Mapping[str, Any]] = []
    rejected: list[Mapping[str, Any]] = []

    for record in records:
        corr = record.get("correlation")
        rec_attempt = corr.get("attempt_id") if isinstance(corr, Mapping) else None
        if attempt_id and rec_attempt and rec_attempt != attempt_id:
            rejected.append(record)
            continue
        eligible.append(record)

    topology = {step: idx for idx, step in enumerate(flow_topology_order)}
    eligible_ids = {
        str(r.get("occurrence_id")) for r in eligible if isinstance(r.get("occurrence_id"), str)
    }
    downstream_ids: set[str] = set()
    for record in eligible:
        occ_id = record.get("occurrence_id")
        if not isinstance(occ_id, str):
            continue
        relations = record.get("relations")
        if isinstance(relations, Sequence):
            for rel in relations:
                if (
                    isinstance(rel, Mapping)
                    and rel.get("type") in {"caused_by", "blocked_by"}
                    and rel.get("target_occurrence_id") in eligible_ids
                ):
                    downstream_ids.add(occ_id)

    d5_fatal_override = d5_primary_code in _D5_FATAL_CODES

    def sort_key(record: Mapping[str, Any]) -> tuple[Any, ...]:
        occ_id = str(record.get("occurrence_id") or "")
        code = str(record.get("code") or "")
        raw_corr = record.get("correlation")
        corr: Mapping[str, Any] = raw_corr if isinstance(raw_corr, Mapping) else {}
        step = str(record.get("cause_step") or corr.get("step_id") or "")
        topo_idx = topology.get(step, 10**9)
        return (
            0 if (d5_primary_code is not None and code == d5_primary_code) else 1,
            1 if occ_id in downstream_ids else 0,
            0 if d5_fatal_override else _source_priority(record),
            SCOPE_RANK.get(str(record.get("scope") or ""), 999),
            SEVERITY_RANK.get(str(record.get("severity") or ""), 999),
            CONFIDENCE_RANK.get(str(record.get("confidence") or ""), 999),
            topo_idx,
            code,
            occ_id,
        )

    ranked = tuple(sorted(eligible, key=sort_key))
    independent = tuple(
        r for r in ranked if str(r.get("occurrence_id") or "") not in downstream_ids
    )
    return RankedDiagnostics(
        primary=ranked[0] if ranked else None,
        ranked=ranked,
        independent_roots=independent,
        rejected_cross_attempt=tuple(rejected),
    )
