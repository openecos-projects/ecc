"""Aggregate one on-demand report without executing tools or touching workspace state."""

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .assessment import Assessment, assess
from .comparison import compare
from .index import ANALYSIS_VERSION, index_status
from .project import Project, QualityError, Selection
from .reader import PlacementResolver, Workspace, identifier, label
from .resources import history
from .timing import analyze_timing
from .tuning.decision import adjudicate

_KEY = re.compile(r"[a-zA-Z][a-zA-Z0-9_.:@-]{0,127}")


@dataclass(frozen=True)
class Query:
    workspace: str | None
    compare: str | None = None
    overrides: tuple[str, ...] = ()
    objectives: tuple[str, ...] = ()
    constraints: tuple[dict, ...] = ()
    expected_revision: int | None = None
    history_limit: int = 16

    def validate(self) -> None:
        if any(
            item is not None and not identifier(item) for item in (self.workspace, self.compare)
        ):
            raise QualityError("Use a project workspace ID, not a path.")
        rev = self.expected_revision
        if rev is not None and (type(rev) is not int or not 0 <= rev < 2**53):
            raise QualityError("Expected revision must be a nonnegative integer.")
        if len(self.overrides) > 16:
            raise QualityError("Too many preview parameters.")
        seen = set()
        for override in self.overrides:
            key, _, value = override.partition("=")
            if (
                len(override.encode()) > 256
                or not label(value, limit=256)
                or ".." in key
                or not _KEY.fullmatch(key)
                or key in seen
            ):
                raise QualityError("Provide distinct parameter keys and simple values.")
            seen.add(key)


def _valid(ws: Workspace) -> bool:
    raw = ws.flow.get("steps")
    names = [s["name"] for s in ws.steps]
    return (
        isinstance(raw, list)
        and 0 < len(raw) == len(names) == len(set(names)) <= 512
        and ws.snapshot.get("workspaceId", ws.workspace_id) == ws.workspace_id
    )


def _siblings(project: Project, selected: Selection, baseline: str | None) -> list[Assessment]:
    def read(key: str) -> Assessment | None:
        ws = project.workspace(key)
        if not _valid(ws):
            if key == baseline:
                raise QualityError("Baseline has no valid ledger.", "QUALITY_UNAVAILABLE")
            return None
        return assess(ws)

    if not selected.history:
        return []
    # Small fixed I/O fan-out. Preserve manifest selection order for repeatability.
    with ThreadPoolExecutor(max_workers=min(4, len(selected.history))) as pool:
        return [report for report in pool.map(read, selected.history) if report is not None]


def _qualification(reports: list[Assessment], comparison: dict) -> None:
    points = {item["workspaceId"]: item for item in comparison["points"]}
    for report in reports:
        states = report.sample["states"]
        point = points[report.ws.workspace_id]
        if "constraint_failed" in point["reasons"]:
            states["eligibility"] = "excluded"
        elif states["eligibility"] == "candidate" and point["status"] != "candidate":
            states["eligibility"] = "review"


def quality_report(
    path: Path,
    query: Query,
    *,
    placement_resolver: PlacementResolver | None = None,
    refresh_index: bool = False,
    clear_index: bool = False,
) -> dict:
    query.validate()
    if refresh_index and clear_index:
        raise QualityError("Choose a single project index operation.")
    project = Project(path, placement_resolver=placement_resolver)
    selection = project.select(query.workspace, query.compare, query.history_limit)
    ws = project.workspace(selection.current)
    if not _valid(ws):
        raise QualityError("Missing or invalid workspace ledger.", "QUALITY_UNAVAILABLE")
    if query.expected_revision is not None and ws.revision != query.expected_revision:
        raise QualityError("Workspace revision changed. Reload the analysis.", "QUALITY_STALE")
    current = assess(ws, overrides=query.overrides, details=True)
    others = _siblings(project, selection, query.compare)
    reports = [current, *others]
    try:
        comparison = compare(
            current.sample,
            [report.sample for report in others],
            baseline_id=query.compare,
            objectives=list(query.objectives),
            constraints=list(query.constraints),
        )
    except ValueError as exc:
        raise QualityError("Invalid objectives, baseline or constraints.") from exc
    if query.compare and comparison["match"] in ("verified", "observational"):
        baseline = next(row for row in others if row.ws.workspace_id == query.compare)
        current.timing = analyze_timing(ws, reference=baseline.ws)
    comparison, tuning = adjudicate(project, current, others, comparison)
    _qualification(reports, comparison)
    hist, cost = history(project, selection, current, others)
    current.parameters["preview"]["cost"] = cost
    if not project.unchanged() or not all(item.ws.unchanged() for item in reports):
        raise QualityError("Project data changed. Reload the analysis.", "QUALITY_STALE")
    hist["index"] = index_status(project, reports, refresh=refresh_index, clear=clear_index)
    return {
        "schemaVersion": 1,
        "analysisVersion": ANALYSIS_VERSION,
        "workspaceId": ws.workspace_id,
        "workspaceRevision": ws.revision,
        "scope": current.plan,
        "states": current.sample["states"],
        "findings": current.findings,
        "metrics": current.sample["metrics"],
        "timing": current.timing,
        "evidence": current.evidence,
        "parameters": current.parameters,
        "comparison": comparison,
        "tuning": tuning,
        "history": hist,
        "issues": ws.issues,
    }
