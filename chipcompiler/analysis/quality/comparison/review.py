"""Project-local PPA review, separated from execution and signoff decisions."""

from dataclasses import asdict

from chipcompiler.analysis.pareto import Objective
from chipcompiler.analysis.quality.reader import mapping

from .experiments import changes, experiments
from .goals import Bound, catalog, deltas, frontier, measurements, parse_goals
from .provenance import digest, match_context, unavailable

_RULE_VERSION = "quality.comparison/1"
_MAX_CHANGES = 64
_MATCHED = {"verified", "observational"}
_UNUSABLE = {
    "execution_unavailable",
    "gate_blocked",
    "delivery_blocked",
    "evidence_conflict",
    "eligibility_excluded",
    "measurement_missing",
}


def _sample(raw: dict) -> dict:
    parameters = mapping(raw.get("parameters"))
    return {
        "workspaceId": raw["workspaceId"],
        "workspaceRevision": raw["workspaceRevision"],
        "states": mapping(raw.get("states")),
        "fingerprint": mapping(raw.get("fingerprint")),
        "metrics": measurements(mapping(raw.get("metrics"))),
        "parameters": parameters,
        "parametersComplete": bool(parameters) and raw.get("parametersComplete") is True,
    }


def _status(states: dict, match: str, blockers: list[str], caveats: list[str]) -> str:
    if states.get("execution") != "completed":
        blockers.append("execution_unavailable")
    if states.get("gate") == "blocked":
        blockers.append("gate_blocked")
    if states.get("delivery") == "blocked":
        blockers.append("delivery_blocked")
    if states.get("evidence") == "conflict":
        blockers.append("evidence_conflict")
    if states.get("eligibility") == "excluded":
        blockers.append("eligibility_excluded")
    if states.get("evidence") != "complete" or states.get("gate") not in {
        "passed",
        "warning",
        "blocked",
    }:
        caveats.append("evidence_incomplete")
    if match not in _MATCHED or blockers:
        return "excluded"
    if match == "observational":
        caveats.append("unverified_provenance")
    if caveats:
        return "observation"
    if states.get("eligibility") == "candidate" and states.get("delivery") in {"ready", "exported"}:
        return "candidate"
    caveats.append("delivery_pending")
    return "screen"


def _paired(current: dict, other: dict) -> bool:
    """Complete per-run journals can cover different execution ranges."""
    return (
        current["parametersComplete"]
        and other["parametersComplete"]
        and current["parameters"].keys() == other["parameters"].keys()
    )


def _point(
    current: dict,
    sample: dict,
    goals: list[Objective],
    bounds: list[Bound],
) -> dict:
    match, reasons = match_context(current, sample)
    blockers: list[str] = []
    caveats: list[str] = []
    metrics = sample["metrics"]
    denied = unavailable(current, sample)
    usable = {key: value for key, value in metrics.items() if key not in denied}
    margins = [bound.margin(usable) for bound in bounds]
    targets = {item.id for item in goals} | {item.metric for item in bounds}
    blockers.extend(sorted({denied[key] for key in targets & denied.keys()}))
    count = None
    if _paired(current, sample):
        count = len(changes(current, sample))
    else:
        caveats.append("parameter_evidence_incomplete")
    if not goals:
        blockers.append("no_objectives")
    if any(item.id not in usable for item in goals) or None in margins:
        blockers.append("measurement_missing")
    if any(m is not None and m < 0 for m in margins):
        blockers.append("constraint_failed")
    status = _status(sample["states"], match, blockers, caveats)
    return {
        "workspaceId": sample["workspaceId"],
        "match": "current" if sample is current else match,
        "reasons": list(dict.fromkeys(reasons + blockers + caveats)),
        "metrics": metrics,
        "margins": margins,
        "status": status,
        "pareto": False,
        "parameterChanges": count,
    }


def _duplicates(samples: list[dict], metrics: set[str]) -> set[str]:
    """A fork that only reruns downstream steps is not another measured trial."""
    seen: set[str] = set()
    duplicates: set[str] = set()
    for sample in samples:
        context = sample["fingerprint"]
        generations = mapping(context.get("metricProofs"))
        if metrics and metrics <= generations.keys():
            proof = digest({key: generations[key] for key in metrics})
        else:
            proof = context.get("proof")
        if isinstance(proof, str) and proof:
            if proof in seen:
                duplicates.add(sample["workspaceId"])
            seen.add(proof)
    return duplicates


def _qualify_peers(samples: list[dict], points: dict[str, dict], metrics: set[str]) -> None:
    """Prefer the valid source of a shared generation over a failed fork.

    A completed measurement outside a user's constraint is still evidence for
    the comparison. A failed attempt alone cannot establish a frontier.
    """
    peers = [row for row in samples[1:] if points[row["workspaceId"]]["match"] in _MATCHED]
    order = {"candidate": 0, "screen": 1, "observation": 2, "excluded": 3}

    def priority(row: dict) -> tuple[bool, bool, int]:
        point = points[row["workspaceId"]]
        return (
            bool(_UNUSABLE.intersection(point["reasons"])),
            row is not samples[0],
            order[point["status"]],
        )

    ranked = sorted([samples[0], *peers], key=priority)
    for key in _duplicates(ranked, metrics):
        points[key]["reasons"].append("repeated_measurement")
        points[key]["status"] = "excluded"
    unusable = _UNUSABLE | {"repeated_measurement"}
    if any(unusable.isdisjoint(points[row["workspaceId"]]["reasons"]) for row in peers):
        return
    for point in points.values():
        point["reasons"].append("no_comparable_peer")
        if point["status"] != "excluded":
            point["status"] = "observation"


def _action(active: dict, points: dict[str, dict], proposals: list[dict]) -> str:
    reasons = set(active["reasons"])
    if not active["metrics"]:
        return "collect_measurements"
    if "no_objectives" in reasons:
        return "select_objectives"
    if "gate_blocked" in reasons:
        return "inspect_constraints"
    if _UNUSABLE.intersection(reasons):
        return "collect_measurements"
    if proposals:
        return "verify_one_change" if proposals[0]["type"] == "verify" else "replay_observation"
    if "constraint_failed" in reasons:
        return "inspect_constraints"
    if "no_comparable_peer" in reasons:
        if len(points) == 1 or any(row["match"] in _MATCHED for row in points.values()):
            return "run_control"
        return "review_provenance"
    if "evidence_incomplete" in reasons:
        return "collect_measurements"
    if any(row["pareto"] and row["match"] != "current" for row in points.values()):
        return "review_tradeoffs"
    return "no_improvement"


def compare(
    current: dict,
    history: list[dict],
    *,
    baseline_id: str | None,
    objectives: list[str],
    constraints: list[dict],
) -> dict:
    """Compare after (current) to before (selected) and review all inspected peers."""
    goals, bounds = parse_goals(objectives, constraints)
    current = _sample(current)
    others = sorted((_sample(row) for row in history), key=lambda row: row["workspaceId"])
    by_id = {row["workspaceId"]: row for row in others}
    if len(by_id) != len(others) or current["workspaceId"] in by_id:
        raise ValueError("Quality comparison requires distinct workspace IDs")
    if baseline_id is not None and baseline_id not in by_id:
        raise ValueError("Quality baseline is unavailable in this project")
    baseline = by_id.get(baseline_id)
    match, reasons = match_context(current, baseline) if baseline else ("none", [])
    denied = unavailable(current, baseline) if baseline else {}
    reasons.extend(sorted(set(denied.values()) - set(reasons)))
    diff = changes(baseline, current, paired_only=True) if baseline else []
    if baseline and not _paired(current, baseline):
        reasons.append("parameter_evidence_incomplete")
    samples = [current, *others]
    points = {row["workspaceId"]: _point(current, row, goals, bounds) for row in samples}
    _qualify_peers(samples, points, set(objectives) | {b.metric for b in bounds})
    for key in frontier(list(points.values()), goals):
        points[key]["pareto"] = True
    suggestions = experiments(current, others, points, goals)
    policy = {
        "ruleVersion": _RULE_VERSION,
        "catalog": catalog(),
        "objectives": list(objectives),
        "constraints": [asdict(bound) for bound in bounds],
    }
    return {
        **policy,
        "dataDigest": digest(samples),
        "policyDigest": digest(policy),
        "baselineId": baseline_id,
        "match": match,
        "reasons": reasons,
        "deltas": deltas(baseline, current, comparable=match in _MATCHED, denied=set(denied))
        if baseline
        else [],
        "parameterChanges": diff[:_MAX_CHANGES],
        "parameterChangeCount": len(diff),
        "points": list(points.values()),
        "experiments": suggestions,
        "nextAction": _action(points[current["workspaceId"]], points, suggestions),
    }
