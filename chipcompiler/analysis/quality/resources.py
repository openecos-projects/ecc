"""Step-level, project-local estimates from observed runs, including singletons."""

import statistics
from dataclasses import dataclass

from .assessment import Assessment
from .comparison import compatibility
from .files import MIB
from .lineage import parent_steps
from .measurements import number
from .project import Project, Selection
from .reader import identifier, label, mapping, quantity


@dataclass(frozen=True)
class Observation:
    workspace: str
    step: str
    tool: str
    attempt: str | None
    success: bool
    failed: bool
    seconds: float | None
    rss: float | None
    host: str | None
    cpu_count: int | None
    conditions: tuple[str, ...]


def _duration(raw: object) -> float | None:
    if not isinstance(raw, str) or len(raw) > 40:
        return None
    parts = raw.split(":")
    if len(parts) != 3:
        return None
    try:
        hours, minutes, seconds = int(parts[0]), int(parts[1]), float(parts[2])
    except ValueError:
        return None
    if hours < 0 or not 0 <= minutes < 60 or not 0 <= seconds < 60:
        return None
    total = hours * 3600 + minutes * 60 + seconds
    return total if 0 < total < 2**53 else None


def observe(assessment: Assessment, step: dict) -> Observation:
    ws = assessment.ws
    name = step["name"]
    tool = label(step.get("tool")) or "unknown"
    attempt = step.get("active_generation_id")
    if not identifier(attempt):
        attempt = None
    obs = mapping(step.get("resource_observation"))
    succeeded = step.get("state") == "Success" and ws.generation_ok(step)
    failed = step.get("state") in ("Incomplete", "Invalid")
    conditions: list[str] = []
    if obs and (
        obs.get("step") != name
        or obs.get("tool") != tool
        or attempt
        and obs.get("attempt_id") != attempt
    ):
        conditions.append("attempt_mismatch")
        obs = {}
        succeeded = False
    seconds = number(obs.get("elapsed_seconds"))
    if seconds is None or seconds <= 0:
        seconds = _duration(step.get("runtime"))
        if seconds is not None:
            conditions.append("legacy_runtime")
    rss = quantity(obs.get("peak_rss_bytes"))
    if (
        obs.get("status") != "available"
        or obs.get("evidence_complete") is not True
        or obs.get("process_tree_isolated") is not True
        or obs.get("scope") != "isolated_worker_process_tree"
        or obs.get("method") != "linux_proc_stat_rss_sum"
        or (quantity(obs.get("sample_count")) or 0) == 0
        or obs.get("missed_processes") != 0
        or not rss
    ):
        rss = None
        if succeeded:
            conditions.append("rss_unavailable")
    if obs.get("resource_domain_exclusive") is not True:
        conditions.append("concurrency_unknown")
    return Observation(
        ws.workspace_id,
        name,
        tool,
        attempt,
        succeeded,
        failed,
        seconds,
        None if rss is None else rss / MIB,
        label(obs.get("host_id")),
        quantity(obs.get("logical_cpu_count")),
        tuple(conditions),
    )


def distribution(values: list[float]) -> dict | None:
    """Inclusive linear percentiles so that even two observations stay in range."""
    if not values:
        return None
    ordered = sorted(values)
    return {
        "count": len(values),
        "min": ordered[0],
        "median": statistics.median(ordered),
        "max": ordered[-1],
        "p90": ordered[0]
        if len(ordered) == 1
        else statistics.quantiles(ordered, n=10, method="inclusive")[-1],
    }


def _totals(rows: list[Observation]) -> tuple[float | None, float | None]:
    elapsed = [r.seconds for r in rows if r.success and r.seconds is not None]
    memory = [r.rss for r in rows if r.success and r.rss is not None]
    return (sum(elapsed) if elapsed else None, max(memory, default=None))


def _references(
    active: Observation,
    observations: list[Observation],
    matches: dict[str, str],
    exact: set[str],
    *,
    preview: bool = False,
) -> dict:
    seen: set[str] = set()
    failed = excluded = 0
    included: list[Observation] = []
    conditions: set[str] = set(active.conditions)
    # Exclude unavailable evidence before de-duplicating inherited generations.
    # A stale sibling may be listed ahead of its valid source in the manifest.
    ranked = sorted(
        observations,
        key=lambda row: (
            row.workspace not in exact,
            row.seconds is None or row.rss is None,
            row.workspace != active.workspace,
        ),
    )
    failed_attempts: set[str] = set()
    for row in ranked:
        if row.failed:
            if not row.attempt or row.attempt not in failed_attempts:
                failed += 1
                if row.attempt:
                    failed_attempts.add(row.attempt)
            continue
        if (
            not row.success
            or row.tool != active.tool
            or matches[row.workspace] in ("incompatible", "insufficient")
            or row.seconds is None
            and row.rss is None
        ):
            excluded += 1
            continue
        if row.attempt:
            if row.attempt in seen:
                excluded += 1
                conditions.add("reused_generation")
                continue
            seen.add(row.attempt)
        included.append(row)
    # Prefer like-for-like repeats when they exist. With only one known setup,
    # show the spread across the project's other comparable parameter choices.
    repeated = [row for row in included if row.workspace in exact]
    if repeated and (preview or len(repeated) > 1):
        excluded += len(included) - len(repeated)
        included = repeated
    ids = [row.workspace for row in included]
    for row in included:
        conditions.update(row.conditions)
    if len(included) == 1:
        conditions.add("single_observation")
    if any(key not in exact for key in ids):
        conditions.add("settings_changed")
    if any(not row.host for row in included):
        conditions.add("host_unknown")
    if len({(row.host, row.cpu_count) for row in included}) > 1:
        conditions.add("host_changed")
    if any(row.rss is not None for row in included):
        conditions.add("sampled_process_rss")
    if not included:
        reference = "none"
    elif any(matches[k] == "observational" for k in ids) or "host_changed" in conditions:
        reference = "observational"
    elif "settings_changed" in conditions:
        reference = "project"
    else:
        reference = "same_settings"
    return {
        "step": active.step,
        "tool": active.tool,
        "currentSeconds": active.seconds,
        "currentPeakRssMiB": active.rss,
        "elapsedSeconds": distribution([r.seconds for r in included if r.seconds is not None]),
        "peakRssMiB": distribution([r.rss for r in included if r.rss is not None]),
        "failed": failed,
        "excluded": excluded,
        "reference": reference,
        "sourceIds": ids,
        "conditions": sorted(conditions),
    }


def history(
    project: Project, selection: Selection, current: Assessment, others: list[Assessment]
) -> tuple[dict, dict]:
    reports = [current, *others]
    matches: dict[str, str] = {}
    workspaces = []
    observations: dict[str, list[Observation]] = {}
    for report in reports:
        ws, sample = report.ws, report.sample
        key = ws.workspace_id
        match = "current" if report is current else compatibility(current.sample, sample)
        matches[key] = match
        rows = [observe(report, step) for step in ws.steps]
        for row in rows:
            observations.setdefault(row.step, []).append(row)
        elapsed, peak = _totals(rows)
        parent = ws.entry.get("source_workspace_id")
        workspaces.append(
            {
                "workspaceId": key,
                "workspaceRevision": ws.revision,
                "states": sample["states"],
                "match": match,
                "elapsedSeconds": elapsed,
                "peakRssMiB": peak,
                "sourceWorkspaceId": parent
                if identifier(parent) and parent in project.workspaces
                else None,
            }
        )
    source_id = current.ws.entry.get("source_workspace_id")
    source = next((item for item in others if item.ws.workspace_id == source_id), None)
    allowed = (
        parent_steps(current, source)
        if source is not None
        and matches[source.ws.workspace_id] in ("incompatible", "insufficient")
        else frozenset()
    )
    affected = current.parameters["preview"]["affected"]
    steps: list[dict] = []
    estimates: list[dict] = []
    for name, rows in observations.items():
        if rows[0].workspace != selection.current:
            continue
        recorded = {report.ws.workspace_id: report.settings.by_step.get(name) for report in reports}
        original = recorded[selection.current]
        exact = {key for key, sig in recorded.items() if sig and sig == original}
        exact.add(selection.current)
        # Only the frozen handoff permits use of an otherwise non-comparable
        # parent's resources. The PPA match and the current figures stay intact.
        step_matches = matches
        if source is not None and name in allowed:
            step_matches = {**matches, source.ws.workspace_id: "observational"}
        summary = _references(rows[0], rows, step_matches, exact)
        if name in allowed and source_id in summary["sourceIds"]:
            summary["conditions"] = sorted({*summary["conditions"], "parent_input_verified"})
        steps.append(summary)
        if name not in affected:
            continue
        target = current.settings.preview_by_step.get(name)
        matches_target = {key for key, sig in recorded.items() if sig and sig == target}
        if name in allowed and isinstance(source_id, str):
            matches_target.discard(source_id)
        predicted = _references(rows[0], rows, step_matches, matches_target, preview=True)
        ids = predicted["sourceIds"]
        estimates.append(
            {
                "step": name,
                "matched": bool(ids) and set(ids) <= matches_target,
                "elapsedSeconds": mapping(predicted["elapsedSeconds"]).get("median"),
                "peakRssMiB": mapping(predicted["peakRssMiB"]).get("p90"),
                "sourceIds": ids,
            }
        )
    review = {
        "total": selection.total,
        "sampled": len(workspaces),
        "truncated": selection.truncated,
        "skipped": selection.skipped + len(selection.history) - len(others),
        "workspaces": workspaces,
        "steps": steps,
    }
    return review, preview_cost(affected, estimates)


def preview_cost(affected: list[str], steps: list[dict]) -> dict:
    """Sum observed median step times and report the largest individual p90 RSS.

    Neither figure models the scheduler's parallelism or simultaneous memory use.
    """
    times = [row["elapsedSeconds"] for row in steps if row["elapsedSeconds"] is not None]
    memory = [row["peakRssMiB"] for row in steps if row["peakRssMiB"] is not None]
    covered = [
        row["step"]
        for row in steps
        if row["elapsedSeconds"] is not None and row["peakRssMiB"] is not None
    ]
    return {
        "elapsedSeconds": sum(times) if times else None,
        "peakRssMiB": max(memory, default=None),
        "coveredSteps": covered,
        "missingSteps": [step for step in affected if step not in covered],
        "estimates": steps,
    }
