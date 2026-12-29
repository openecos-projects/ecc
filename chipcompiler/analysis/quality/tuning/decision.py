"""One reviewable project-tuning decision, independent of the QoR score."""

from dataclasses import dataclass, replace

from chipcompiler.analysis.qor.triage import (
    congestion_core_util,
    valid_utilization_target,
    verified_route_overflow,
)

from ..assessment import Assessment
from ..comparison.goals import frontier, parse_goals
from ..comparison.provenance import digest
from ..project import Project
from .options import Option, allowed, defaults, hints, project_options, same
from .priors import benchmark_hints
from .qor import qor_hints

_VERSION = "ecc.tuning/1"
_LIMIT = 48


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    winner: Option | None = None
    trial: dict | None = None


def _guard(current: Assessment, active: dict, qor: list[str]) -> Decision | None:
    reasons = set(active["reasons"]) | set(qor)
    if "gate_blocked" in reasons or any(f["severity"] == "blocker" for f in current.findings):
        return Decision("resolve_blockers", "gate_blocked")
    if "delivery_blocked" in reasons:
        return Decision("resolve_blockers", "delivery_blocked")
    if "evidence_conflict" in reasons:
        return Decision("review_evidence", "evidence_conflict")
    if "execution_unavailable" in reasons:
        return Decision("review_evidence", "execution_unavailable")
    if "evidence_incomplete" in reasons or "eligibility_excluded" in reasons:
        return Decision("review_evidence", "evidence_incomplete")
    if any(row["status"] in ("drift", "conflict") for row in current.parameters["records"]):
        return Decision("review_evidence", "parameter_drift")
    if not current.settings.complete:
        return Decision("review_evidence", "parameters_incomplete")
    if "no_objectives" in reasons:
        return Decision("select_objectives", "objective_missing")
    if "measurement_missing" in reasons:
        return Decision("review_evidence", "measurement_missing")
    return None


def _utilization_trial(current: Assessment, item: Option, records: dict) -> bool:
    """The catalog excludes fixed outlines. Apply the same area policy as QoR."""
    if item.key != "floorplan.core_util":
        return True
    previous = records[item.key]["current"]
    if not isinstance(previous, int | float) or not isinstance(item.value, int | float):
        return False
    if not valid_utilization_target(item.value):
        return False
    if item.value > previous:
        return item.source == "project"
    # Only completed, separately measured route and DRC evidence may justify
    # reducing utilization. A warning from placement can never populate this pair.
    values = current.sample["metrics"]
    sources = current.metric_sources
    folder = current.ws.step_dir(current.ws.step("routing") or {})
    if not (
        folder
        and sources.get("route_la_total_overflow", "").startswith("routing/")
        and sources.get("drc_count", "").startswith("drc/")
    ):
        return False
    payload = current.ws.read_json(folder / "feature/routing.step.json")
    target = congestion_core_util(
        previous,
        route_la_total_overflow=verified_route_overflow(
            payload, values.get("route_la_total_overflow")
        ),
        drc_count=values.get("drc_count"),
        fixed_outline=False,
    )
    return target is not None and same(target, item.value)


def _check(item: Option, records: dict, current: Assessment) -> Option:
    """Recheck a measured edit using the same resolver as manual preview."""
    if item.rejected:
        return item
    row = records[item.key]
    before = row.get("current")
    check = current.settings.checker
    if same(before, item.value):
        return replace(item, rejected="same_value")
    if (
        row.get("status") not in ("resolved", "overridden")
        or not row.get("firstAffected")
        or row.get("drift")
        or not allowed(row, before)
        or not same(row.get("resolved"), before)
        or not same(row.get("config", before), before)
        or not _utilization_trial(current, item, records)
    ):
        return replace(item, rejected="invalid_candidate")
    if check is None or not check(item.key, item.value):
        return replace(item, rejected="preview_unavailable")
    return item


def _project_choice(comparison: dict, options: list[Option]) -> Decision | None:
    """Rank only usable, independently supported edits, retaining ties."""
    by_id = {o.workspace: o for o in options if not o.rejected}
    trials = [
        trial
        for trial in comparison["experiments"]
        if trial["workspaceId"] in by_id and not trial["conflicts"]
    ]
    if not trials:
        return None
    point = {row["workspaceId"]: row for row in comparison["points"]}
    goals, _ = parse_goals(comparison["objectives"], [])
    acceptable = frontier([point[t["workspaceId"]] for t in trials], goals)
    trials = [t for t in trials if t["workspaceId"] in acceptable]
    if not trials:
        return None
    rank = {"candidate": 0, "screen": 1, "observation": 2}
    best = min(rank[point[t["workspaceId"]]["status"]] for t in trials)
    strongest = [t for t in trials if rank[point[t["workspaceId"]]["status"]] == best]
    if len(strongest) != 1:
        return Decision("review_tradeoffs", "project_alternatives")
    trial = strongest[0]
    # A lower priority metric may regress, but competing explicit objectives
    # deserve a user decision unless a mandatory constraint is being restored.
    if set(trial["regressed"]).intersection(comparison["objectives"]) and (
        "constraint_failed" not in comparison["points"][0]["reasons"]
    ):
        return Decision("review_tradeoffs", "review_tradeoffs")
    winner = by_id[trial["workspaceId"]]
    if trial["type"] == "verify":
        return Decision("verify_project", "project_verified", winner, trial)
    return Decision("replay_project", "project_observation", winner, trial)


def _choose(
    comparison: dict,
    projects: list[Option],
    benchmarks: list[Option],
    references: list[Option],
) -> Decision:
    if choice := _project_choice(comparison, projects):
        return choice
    active = comparison["points"][0]
    if "constraint_failed" in active["reasons"]:
        return Decision("review_constraints", "constraint_failed")
    candidates = [option for option in benchmarks if not option.rejected]
    if len(candidates) > 1:
        return Decision("review_tradeoffs", "competing_values")
    if candidates:
        return Decision("inspect_benchmark", "benchmark_matched", candidates[0])
    if any(o.rejected == "project_counterevidence" for o in projects + benchmarks):
        return Decision("review_evidence", "project_counterevidence")
    if any(option.rejected == "constraint_failed" for option in projects):
        return Decision("review_constraints", "constraint_failed")
    if any(option.rejected == "preview_unavailable" for option in projects + benchmarks):
        return Decision("review_evidence", "preview_unavailable")
    if any(option.rejected == "invalid_candidate" for option in projects + benchmarks):
        return Decision("review_evidence", "invalid_candidate")
    if comparison["nextAction"] == "review_tradeoffs":
        return Decision("review_tradeoffs", "review_tradeoffs")
    if references:
        return Decision("inspect_reference", "qor_reference")
    if "no_comparable_peer" in active["reasons"]:
        return Decision("run_control", "no_comparable_peer")
    return Decision("no_improvement", "no_improvement")


def _published(comparison: dict, decision: Decision) -> dict:
    """Retain the older nextAction vocabulary without publishing two plans."""
    action = {
        "verify_project": "verify_one_change",
        "replay_project": "replay_observation",
        "resolve_blockers": "inspect_constraints",
        "review_constraints": "inspect_constraints",
        "review_evidence": "collect_measurements",
        "inspect_benchmark": "run_control",
        "inspect_reference": "run_control",
    }.get(decision.action, decision.action)
    if action == "run_control" and comparison["nextAction"] == "review_provenance":
        action = "review_provenance"
    return {
        **comparison,
        "experiments": [decision.trial] if decision.trial else [],
        "nextAction": action,
    }


def adjudicate(
    project: Project, current: Assessment, peers: list[Assessment], comparison: dict
) -> tuple[dict, dict]:
    """Select at most one preview. Keep the input data and policy hashes independent."""
    records = {row["key"]: row for row in current.parameters["records"]}
    qor, status = current.qor_observations or qor_hints(current.ws, current.parameters)
    prior, notes, checksum = benchmark_hints(project, current, comparison)
    blocked = _guard(current, comparison["points"][0], status)
    observed = project_options(current.sample, [p.sample for p in peers], comparison, records)
    conflicts = [t for t in comparison["experiments"] if t["conflicts"]]
    projects = []
    for row in observed:
        if any(t["key"] == row.key and same(t["to"], row.value) for t in conflicts):
            row = replace(row, rejected="project_counterevidence")
        projects.append(row if blocked else _check(row, records, current))
    benchmarks = []
    for row in hints("benchmark", prior, records):
        if any(o.matches(row) and o.rejected for o in projects):
            row = replace(row, rejected="project_counterevidence")
        elif not blocked:
            row = _check(row, records, current)
        benchmarks.append(row)
    references = hints("qor", qor, records)
    decision = blocked or _choose(comparison, projects, benchmarks, references)
    winner = decision.winner
    options = projects + benchmarks + references
    options += defaults(options, current.findings, records)
    if winner:
        options.sort(key=lambda option: (option is not winner, option.key != winner.key))
    explanations = [item.reference(winner) for item in options]
    reasons = [decision.reason, *status, *notes]
    if not winner and not blocked:
        reasons.extend(o.rejected for o in projects + benchmarks if o.rejected)
    if references:
        reasons.append("qor_reference")
    if any(o.source == "default" for o in options):
        reasons.append("default_reference")
    report = {
        "ruleVersion": _VERSION,
        "action": decision.action,
        "selection": winner.select(records[winner.key]) if winner else None,
        "reasons": list(dict.fromkeys(reasons))[:24],
        "references": explanations[:_LIMIT],
        "omitted": max(0, len(options) - _LIMIT),
    }
    report["decisionDigest"] = digest(
        [comparison["dataDigest"], comparison["policyDigest"], checksum, report, explanations]
    )
    return _published(comparison, decision), report
