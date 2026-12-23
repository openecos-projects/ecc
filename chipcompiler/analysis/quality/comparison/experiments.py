"""Single-change, manually verifiable experiment suggestions from the same project."""

import re
from collections import defaultdict

from chipcompiler.analysis.pareto import Objective
from chipcompiler.utility.json import finite_number

from .goals import frontier, trend
from .provenance import digest, unavailable

_KEY = re.compile(r"[a-zA-Z][a-zA-Z0-9_.:@-]{0,127}")
_LABEL = re.compile(r"[A-Za-z0-9_+-][A-Za-z0-9_+ .-]{0,95}")
_CHECKS = [
    "verify_inputs",
    "verify_builds",
    "repeat_baseline",
    "isolate_parameter",
    "remeasure_objectives",
    "recheck_constraints",
    "full_flow_signoff",
]
# Partial native build IDs are common on legacy runs. They allow an explicitly
# unverified replay, but missing or inconsistent measurement contexts do not.
_NO_REPLAY = {
    "tools_missing",
    "flow_missing",
    "models_missing",
    "metrics_missing",
    "generation_missing",
    "evidence_conflict",
    "evidence_incomplete",
    "repeated_measurement",
}


def safe_scalar(value: object) -> bool | float | str | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        # A hash, free-form command, path or a nested value is not a preview.
        return value if _LABEL.fullmatch(value) and ".." not in value else None
    return finite_number(value)


def changes(before: dict, after: dict, *, paired_only: bool = False) -> list[dict]:
    """Use shared inputs for display and include unpaired inputs in attribution checks."""
    first, second = before["parameters"], after["parameters"]
    if not first or not second:
        return []
    rows = []
    keys = first.keys() & second.keys() if paired_only else first.keys() | second.keys()
    for key in sorted(keys):
        a, b = first.get(key), second.get(key)
        same_type = isinstance(a, bool) == isinstance(b, bool)
        if key in first and key in second and same_type and a == b:
            continue
        visible = bool(_KEY.fullmatch(key)) and ".." not in key
        rows.append(
            {
                "key": key if visible else "redacted",
                "baseline": safe_scalar(a) if visible else None,
                "current": safe_scalar(b) if visible else None,
            }
        )
    return rows


def _effects(first: dict, second: dict) -> tuple[list[str], list[str]]:
    improved: list[str] = []
    regressed: list[str] = []
    for key in sorted(first.keys() & second.keys()):
        effect = trend(key, finite_number(second[key] - first[key]))
        if effect == "improved":
            improved.append(key)
        elif effect == "regressed":
            regressed.append(key)
    return improved, regressed


def addresses_goal(active: dict, trial: dict, objectives: list[str]) -> bool:
    first, second = active["metrics"], trial["metrics"]
    if trial["status"] == "excluded" or any(
        key not in first or key not in second for key in objectives
    ):
        return False
    # A feasible trial may sacrifice objective value to get back inside a
    # user guardrail. Keep the loss visible alongside the recovered margin.
    return any(trend(key, second[key] - first[key]) == "improved" for key in objectives) or any(
        margin is not None and margin < 0 for margin in active["margins"]
    )


def observations(
    current: dict, others: list[dict], points: dict[str, dict]
) -> dict[str, list[tuple[dict, dict]]]:
    groups = defaultdict(list)
    for sample in others:
        point = points[sample["workspaceId"]]
        denied_replay = _NO_REPLAY.intersection(point["reasons"])
        if point["status"] == "excluded":
            # A failed, fully identified repeat is counterevidence only.
            # It cannot be selected as a witness by the frontier below.
            denied_replay.discard("evidence_incomplete")
        if (
            point["parameterChanges"] != 1
            or point["match"] not in {"verified", "observational"}
            or denied_replay
        ):
            continue
        change = changes(current, sample)[0]
        if (
            change["baseline"] is None
            or change["current"] is None
            or len(f"{change['key']}={change['current']}".encode()) > 256
        ):
            continue
        denied = unavailable(current, sample)
        usable = {k: v for k, v in point["metrics"].items() if k not in denied}
        groups[digest(change)].append(({**point, "metrics": usable}, change))
    return groups


def experiments(
    current: dict, others: list[dict], points: dict[str, dict], goals: list[Objective]
) -> list[dict]:
    """Return observed values only. Multi-knob changes never imply causality."""
    active = points[current["workspaceId"]]
    objectives = [goal.id for goal in goals]
    if (
        not objectives
        or not current["parametersComplete"]
        or current["states"].get("execution") != "completed"
        or {"gate_blocked", "delivery_blocked", "eligibility_excluded"}.intersection(
            active["reasons"]
        )
        or _NO_REPLAY.intersection(active["reasons"])
        or "measurement_missing" in active["reasons"]
    ):
        return []
    results = []
    groups = observations(current, others, points)
    controls = [active] + [
        point
        for point in points.values()
        if point is not active and point["parameterChanges"] == 0 and point["status"] != "excluded"
    ]
    # First choose a witness for each independent change. The tuning decision
    # compares changes only after verifying their support and preview. Otherwise
    # an unusable or contradicted observation can hide the best feasible trial.
    for group in groups.values():
        isolated = frontier([point for point, _ in group], goals)
        usable = [(point, change) for point, change in group if point["workspaceId"] in isolated]
        if not usable:
            continue
        # A duplicate configuration does not get a better rank by being tried
        # repeatedly. Prefer stronger evidence, then use a reproducible witness.
        rank = {"candidate": 0, "screen": 1, "observation": 2}
        source, change = min(
            usable, key=lambda pair: (rank[pair[0]["status"]], pair[0]["workspaceId"])
        )
        if not addresses_goal(active, source, objectives):
            continue
        improved, regressed = _effects(active["metrics"], source["metrics"])
        # An effect inside the spread of unchanged controls is not stable.
        conflicts = sum(
            any(not addresses_goal(control, point, objectives) for control in controls)
            for point, _ in group
        )
        verified = source["status"] in {"candidate", "screen"} and not conflicts
        results.append(
            {
                "workspaceId": source["workspaceId"],
                "key": change["key"],
                "from": change["baseline"],
                "to": change["current"],
                "type": "verify" if verified else "replay",
                "improved": improved,
                "regressed": regressed,
                "repeats": len(group),
                "conflicts": conflicts,
                "checks": list(_CHECKS),
            }
        )
    return sorted(
        results,
        key=lambda row: (
            row["type"] != "verify",
            bool(row["conflicts"]),
            row["conflicts"] - row["repeats"],
            row["key"],
            row["workspaceId"],
        ),
    )
