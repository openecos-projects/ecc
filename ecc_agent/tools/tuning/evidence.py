"""Compare physical QoR in canonical units using committed workspace evidence."""

from pathlib import Path

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard, read_object
from ecc_agent.tools.diagnostics import _number
from ecc_agent.tools.local_project import LocalProject

from .contract import TARGETS

# Multiple corners are reduced conservatively for each goal.
_METRICS = {
    "sta_frequency_mhz": ("frequencyMhz", "MHz", min),
    "sta_setup_wns": ("setupWnsNs", "ns", min),
    "sta_hold_wns": ("holdWnsNs", "ns", min),
    "die_area": ("dieAreaUm2", "um^2", max),
    "drc_count": ("drcCount", "count", max),
    "emir_ir_drop": ("irDropMv", "mV", max),
    "ir_drop_mv": ("irDropMv", "mV", max),
    "power_total_uw": ("totalUw", "uW", max),
}


def evidence(project: LocalProject, workspace: str) -> tuple[Arguments, Arguments, int | None]:
    root = PathGuard(project.path).resolve_unlinked(project.workspace(workspace))
    path = PathGuard(root).resolve_unlinked("home/engineering-snapshot.json")
    snapshot = read_object(path) if path.is_file() else {}
    if snapshot.get("workspaceId", workspace) != workspace:
        raise ToolError("Unexpected workspace in engineering snapshot")
    steps = {s["name"]: s["state"] for s in snapshot.get("flow", {}).get("steps", [])}
    metrics: Arguments = {}
    power: dict[tuple[str, str], dict[str, float]] = {}
    for row in snapshot.get("metrics", snapshot.get("qorAssessment", {}).get("metrics", [])):
        value = _number(row.get("value"))
        if value is None:
            continue
        metric = row["id"]
        if metric in _METRICS:
            key, unit, reduce = _METRICS[metric]
            if row.get("unit") == unit:
                metrics[key] = reduce(metrics.get(key, value), value)
        elif row.get("unit") == "uW":
            for stage in ("power_analysis", "synthesis"):
                component = metric.removeprefix(stage + "_").removeprefix("power_")
                if metric.startswith(stage + "_") and component in {"dynamic_uw", "leakage_uw"}:
                    power.setdefault((stage, row.get("corner") or ""), {})[component] = value
    total = _number((snapshot.get("qorSnapshotExtension") or {}).get("power", {}).get("totalUw"))
    total = metrics.pop("totalUw", total)
    if total is not None:
        metrics["powerMw"] = total / 1000
    else:
        for stage in ("power_analysis", "synthesis"):
            totals = [sum(v.values()) for (s, _), v in power.items() if s == stage and len(v) == 2]
            if totals:
                metrics["powerMw"] = max(totals) / 1000
                break
    if steps.get("emir") == "Success" and "irDropMv" not in metrics:
        emir = next(s for s in snapshot["flow"]["steps"] if s["name"] == "emir")
        if directory := emir.get("directory"):
            report = PathGuard(root).resolve_unlinked(Path(directory) / "report/ir.rpt")
            if report.is_file() and (drop := worst_ir_drop(report)) is not None:
                metrics["irDropMv"] = drop
    return metrics, steps, snapshot.get("workspaceRevision")


def worst_ir_drop(report: Path) -> float | None:
    # iEMIR sorts ir.rpt by decreasing voltage drop / ground bounce (volts).
    with report.open(encoding="utf-8") as stream:
        for line in stream:
            fields = line.split()
            if not fields or line.startswith(("#", "Design")):
                continue
            try:
                actual, ideal = map(float, fields[:2])
            except ValueError:
                return None
            return _number(1000 * abs(actual - ideal))
    return None


def goal_check(metrics: Arguments, targets: Arguments) -> Arguments:
    checks = {}
    for key, target in targets.items():
        actual = metrics.get(TARGETS[key])
        checks[key] = (
            None
            if actual is None
            else (actual <= target if key.startswith("max") else actual >= target)
        )
    return {"satisfied": all(v is True for v in checks.values()), "checks": checks}


def rank(metrics: Arguments, targets: Arguments, objective: str) -> tuple:
    checks = goal_check(metrics, targets)["checks"]
    # Prefer measured goal attainment, then relative shortfall, then objective.
    loss = sum(
        abs(metrics[TARGETS[k]] - targets[k]) / max(1, abs(targets[k]))
        for k, passed in checks.items()
        if passed is False
    )
    ordering = {
        "balanced": ("drcCount", "setupWnsNs", "holdWnsNs", "dieAreaUm2", "powerMw"),
        "timing": ("setupWnsNs", "holdWnsNs", "frequencyMhz"),
        "area": ("dieAreaUm2",),
        "power": ("powerMw",),
    }
    return (
        sum(v is not True for v in checks.values()),
        sum(v is None for v in checks.values()),
        loss,
        *(
            metrics[k] * (-1 if k in {"frequencyMhz", "setupWnsNs", "holdWnsNs"} else 1)
            if k in metrics
            else float("inf")
            for k in ordering[objective]
        ),
    )
