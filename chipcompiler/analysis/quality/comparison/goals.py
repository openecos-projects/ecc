"""User-supplied objectives and bounds on observed, canonical ECC measurements."""

from collections.abc import Mapping
from dataclasses import dataclass

from chipcompiler.analysis.pareto import Objective, rank_points
from chipcompiler.analysis.qor.metric_registry import METRIC_REGISTRY
from chipcompiler.analysis.quality.measurements import POWER, measured_number, unit
from chipcompiler.utility.json import finite_number

# power_analysis exports this precise dynamic + leakage sum, separately from
# the rounded tool total and the synthesis estimate. Never mix the three.
_METRICS = {**METRIC_REGISTRY, POWER: (unit(POWER), "lower_is_better")}
_DIRECTION = {"higher_is_better": "maximize", "lower_is_better": "minimize"}
_CATALOG = {
    key: {"metric": key, "unit": unit, "direction": _DIRECTION.get(polarity, "observe")}
    for key, (unit, polarity) in _METRICS.items()
    if unit
}


def catalog() -> list[dict]:
    return [dict(_CATALOG[key]) for key in sorted(_CATALOG)]


def measurements(values: Mapping) -> dict[str, float]:
    """Keep measured zero, reject invalid numbers and physically impossible values."""
    result = {}
    for key in _CATALOG.keys() & values.keys():
        value = measured_number(key, values[key])
        if value is not None:
            result[key] = value
    return dict(sorted(result.items()))


@dataclass(frozen=True)
class Bound:
    metric: str
    operator: str
    value: float
    unit: str

    def margin(self, values: dict[str, float]) -> float | None:
        actual = values.get(self.metric)
        if actual is None:
            return None
        delta = actual - self.value if self.operator == ">=" else self.value - actual
        return finite_number(delta)


def _bound(raw: dict) -> Bound:
    if not isinstance(raw, dict) or set(raw) != {"metric", "operator", "value", "unit"}:
        raise ValueError("Invalid constraint fields")
    key, operator, unit = raw["metric"], raw["operator"], raw["unit"]
    value = finite_number(raw["value"])
    if not isinstance(key, str) or key not in _CATALOG or _CATALOG[key]["unit"] != unit:
        raise ValueError("Constraint requires a registered metric and its canonical unit")
    if operator not in (">=", "<=") or value is None:
        raise ValueError("Constraint requires >= or <= and a finite numeric limit")
    return Bound(key, operator, value, unit)


def parse_goals(
    objectives: list[str], constraints: list[dict]
) -> tuple[list[Objective], list[Bound]]:
    """Validate target direction and units once, independently of workspace contents."""
    if len(objectives) > 3 or len(constraints) > 16:
        raise ValueError("At most three objectives and sixteen constraints are allowed")
    goals = []
    for key in objectives:
        row = _CATALOG.get(key) if isinstance(key, str) else None
        if row is None or row["direction"] == "observe":
            raise ValueError("Objective requires a registered metric with a known direction")
        goals.append(Objective(key, row["unit"], row["direction"]))
    if len(set(objectives)) != len(goals):
        raise ValueError("Duplicate objectives")
    bounds = [_bound(row) for row in constraints]
    if len({(b.metric, b.operator) for b in bounds}) != len(bounds):
        raise ValueError("Duplicate constraint for metric and operator")
    return goals, bounds


def trend(metric: str, delta: float | None) -> str:
    direction = _CATALOG[metric]["direction"]
    if delta is None or direction == "observe":
        return "unknown"
    if delta == 0:
        return "unchanged"
    return "improved" if (delta > 0) == (direction == "maximize") else "regressed"


def frontier(points: list[dict], goals: list[Objective]) -> set[str]:
    """Weaker evidence must never dominate a signoff-qualified design."""
    result: set[str] = set()
    for status in ("candidate", "screen", "observation"):
        candidates = {
            point["workspaceId"]: [point["metrics"][goal.id] for goal in goals]
            for point in points
            if point["status"] == status and "no_comparable_peer" not in point["reasons"]
        }
        if candidates:
            result.update(p["id"] for p in rank_points(candidates, goals) if p["rank"] == 0)
    return result


def deltas(baseline: dict, current: dict, *, comparable: bool, denied: set[str]) -> list[dict]:
    first, second = baseline["metrics"], current["metrics"]
    old_corners = baseline["fingerprint"].get("corners", {})
    new_corners = current["fingerprint"].get("corners", {})
    rows = []
    for key in sorted(first.keys() | second.keys()):
        before, after = first.get(key), second.get(key)
        delta = None
        if comparable and key not in denied and before is not None and after is not None:
            delta = finite_number(after - before)
        rows.append(
            {
                "metric": key,
                "unit": _CATALOG[key]["unit"],
                "baseline": before,
                "current": after,
                "delta": delta,
                "trend": trend(key, delta),
                "baselineCorner": old_corners.get(key),
                "currentCorner": new_corners.get(key),
            }
        )
    return rows
