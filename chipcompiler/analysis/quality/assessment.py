"""Project the same committed facts into independent, non-mutating decisions."""

from dataclasses import dataclass, field

from .comparison import fingerprint
from .evidence import analyze_evidence
from .findings import diagnose, finding, relate
from .measurements import Measurements, measure
from .parameters import ParameterSnapshot, inspect_parameters
from .reader import Workspace, mapping, records
from .scope import scope
from .timing import analyze_timing
from .tuning.qor import qor_hints


@dataclass
class Assessment:
    ws: Workspace
    plan: dict
    sample: dict
    findings: list[dict]
    timing: dict
    evidence: dict
    parameters: dict
    settings: ParameterSnapshot
    metric_sources: dict[str, str] = field(default_factory=dict)
    qor_observations: tuple[list[dict], list[str]] | None = None


def _gate(ws: Workspace, findings: list[dict], execution: str, plan: dict) -> str:
    if execution == "gate_blocked" or any(
        item["severity"] == "blocker" and item["gate"] for item in findings
    ):
        return "blocked"
    if not ws.checklist.get("checklist") or execution != "completed":
        return "unknown"
    if not plan["completedSteps"] or any(
        item["code"]
        in ("policy_missing", "invalid_checklist", "checklist_conflict", "gate_conflict")
        for item in ws.issues
    ):
        return "unknown"
    if plan["fullFlow"] and ws.checklist.get("status") == "blocked":
        return "blocked"
    return "warning" if any(item["severity"] == "warning" for item in findings) else "passed"


def _coverage(ws: Workspace, data: Measurements, timing: dict, evidence: dict, plan: dict) -> str:
    if not plan["completedSteps"]:
        return "unknown"
    if not ws.snapshot_current:
        ws.issue("snapshot_mismatch", "home/engineering-snapshot.json")
    if not ws.checklist.get("checklist"):
        ws.issue("checklist_missing", "home/checklist.json")
    physical = evidence.get("physical", {})
    if (
        timing.get("status") == "conflict"
        or any(physical.get(kind, {}).get("detail") == "conflict" for kind in ("drc", "lvs"))
        or any(row["code"].endswith("_conflict") for row in ws.issues)
    ):
        return "conflict"
    if (
        len(plan["completedSteps"]) != len(plan["requestedSteps"])
        or data.invalid_steps
        or not data.values
        or timing.get("status") in ("missing", "stale", "partial")
        or any(
            issue["code"]
            in (
                "snapshot_mismatch",
                "checklist_missing",
                "policy_missing",
                "legacy_generation",
                "run_mismatch",
                "gate_unavailable",
                "stale_artifact",
                "count_unverified",
                "metric_invalid",
                "invalid_checklist",
                "metrics_missing",
                "feature_version_unknown",
                "metric_source_mismatch",
                "antenna_coverage_unknown",
                "violation_total_unknown",
            )
            for issue in ws.issues
        )
    ):
        return "partial"
    return "complete"


def _delivery(ws: Workspace, plan: dict, execution: str, gate: str, proof: str) -> str:
    if plan["source"] == "unknown":
        return "unknown"
    if not plan["fullFlow"]:
        return "not_requested"
    if gate == "blocked" or execution in ("failed", "resource_stopped", "gate_blocked"):
        return "blocked"
    signoff = mapping(ws.snapshot.get("signoffAssessment"))
    if not ws.snapshot_current:
        return "unknown"
    if signoff.get("status") == "blocked":
        return "blocked"
    if execution != "completed" or proof != "complete" or gate not in ("passed", "warning"):
        return "pending"
    groups = records(signoff.get("groups"))
    if not groups or any(g.get("status") not in ("ready", "attention") for g in groups):
        return "pending"
    if mapping(signoff.get("provenance")).get("packageScope") != "full_rtl2gds":
        return "not_requested"
    if signoff.get("status") in ("ready", "attention"):
        return "ready"
    return "unknown"


def _states(ws: Workspace, plan: dict, execution: str, gate: str, proof: str) -> dict:
    delivery = _delivery(ws, plan, execution, gate, proof)
    eligibility = "review"
    if (
        execution in ("failed", "gate_blocked", "resource_stopped", "cancelled")
        or delivery == "blocked"
        or proof == "conflict"
        or gate == "blocked"
    ):
        eligibility = "excluded"
    elif execution != "completed":
        eligibility = "unknown"
    elif delivery == "ready" and gate in ("warning", "passed") and proof == "complete":
        eligibility = "candidate"
    return {
        "execution": execution,
        "gate": gate,
        "evidence": proof,
        "delivery": delivery,
        "eligibility": eligibility,
    }


def assess(ws: Workspace, *, overrides: tuple[str, ...] = (), details: bool = False) -> Assessment:
    plan, execution = scope(ws)
    data = measure(ws)
    findings = diagnose(ws, plan, execution, data)
    params, parameters = inspect_parameters(ws, overrides, details=details)
    # A sibling can become a proposed experiment. Apply the same persisted
    # gate and consistency checks there, without generating peer prescriptions.
    observations = qor_hints(ws, parameters)
    guards = observations[1]
    context = fingerprint(
        ws,
        revisions=data.revisions,
        metric_sources=data.metric_sources,
        effective_parameters=params.values,
    )
    timing = analyze_timing(ws, summary_only=not details)
    evidence = analyze_evidence(ws, summary_only=not details)
    if details:
        relate(findings, timing, parameters)
        drift = [
            row["key"] for row in parameters["records"] if row["status"] in ("drift", "conflict")
        ]
        if drift:
            drift_issue = finding("parameter_drift", None, "verify_parameters", "parameters")
            drift_issue["relatedKeys"] = drift[:16]
            findings.append(drift_issue)
    gate = _gate(ws, findings, execution, plan)
    proof = _coverage(ws, data, timing, evidence, plan)
    if "gate_blocked" in guards and gate != "blocked":
        gate = "blocked"
        findings.insert(
            0,
            finding(
                "quality_gate", None, "review_gate", "home/qor_report.json", severity="blocker"
            ),
        )
    if "evidence_conflict" in guards:
        proof = "conflict"
    if proof in ("partial", "conflict") or gate == "unknown" and execution == "completed":
        code = "evidence_conflict" if proof == "conflict" else "evidence_missing"
        findings.append(finding(code, None, "verify_coverage", "evidence"))
    states = _states(ws, plan, execution, gate, proof)
    sample = {
        "workspaceId": ws.workspace_id,
        "workspaceRevision": ws.revision,
        "fingerprint": context,
        "parameters": params.values,
        "parametersComplete": params.complete,
        "states": states,
        "metrics": data.values,
    }
    return Assessment(
        ws,
        plan,
        sample,
        findings,
        timing,
        evidence,
        parameters,
        params,
        data.metric_sources,
        observations,
    )
