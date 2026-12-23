"""Keep one actionable observation per gate and show dependent losses as effects."""

import operator

from chipcompiler.analysis.qor.gate_catalog import (
    QOR_STEP_GATE_IDS,
    step_gate_policy,
)
from chipcompiler.data.config_params.capabilities import recommendation_allowed
from chipcompiler.data.config_params.scope import split_step_key
from chipcompiler.data.parameter_schema import lookup_schema

from .checks import scoped_checks
from .measurements import Measurements, number, unit
from .reader import Workspace, identifier, mapping, records

_COMPARISONS = {
    "==": operator.eq,
    "<=": operator.le,
    ">=": operator.ge,
    "<": operator.lt,
    ">": operator.gt,
}
_ACTIONS = {
    "qor.sta.setup_closed": "review_setup_paths",
    "qor.sta.hold_closed": "review_hold_paths",
    "qor.sta.drv_clean": "inspect_drv",
    "qor.drc.clean": "inspect_geometry",
    "qor.gds_drc.clean": "inspect_geometry",
    "qor.gds_lvs.clean": "trace_connectivity",
    "qor.lvs.clean": "trace_connectivity",
    "qor.antenna.clean": "review_antenna",
    "qor.rcx.corner_coverage": "verify_coverage",
    "qor.rcx.spef_parse_health": "verify_coverage",
}
_SEVERITY = {"blocker": 0, "warning": 1, "review": 2}


def finding(
    code: str,
    step: str | None,
    action: str,
    source: str,
    *,
    severity: str = "review",
    gate: str | None = None,
    affected: list[str] | None = None,
    metric: dict | None = None,
) -> dict:
    item = metric or {}
    key = item.get("id")
    key = key if identifier(key) else None
    op = item.get("operator")
    return {
        "id": f"{code}.{step or 'workspace'}.{gate or action}",
        "step": step,
        "code": code,
        "severity": severity,
        "gate": gate,
        "metric": key,
        "value": number(item.get("actual")),
        "unit": "%" if key == "measured_utilization_pct" else unit(key or ""),
        "operator": op if isinstance(op, str) and op in _COMPARISONS else None,
        "threshold": number(item.get("expected")),
        "source": source,
        "affectedSteps": affected or [],
        "action": action,
        "relatedKeys": [],
    }


def _violated(check: dict) -> bool:
    op = check.get("operator")
    actual, expected = number(check.get("actual")), number(check.get("expected"))
    return (
        isinstance(op, str)
        and op in _COMPARISONS
        and actual is not None
        and expected is not None
        and not _COMPARISONS[op](actual, expected)
    )


def _failed(ws: Workspace, plan: dict, execution: str) -> dict:
    name, kind = plan["failedStep"], plan["failureKind"]
    step = ws.step(name) if name else None
    facts = mapping(mapping(mapping(step).get("failure")).get("facts"))
    metric: dict = {}
    code, action = "flow_failure", "inspect_tool_failure"
    if execution == "resource_stopped":
        code, action = "resource_stop", "inspect_resource_limits"
    elif execution == "cancelled":
        code, action = "interrupted", "verify_scope"
    elif kind == "input_error":
        action = "review_inputs"
    elif kind == "outputs_missing":
        action = "verify_artifacts"
    if facts.get("classification") == "UTILIZATION_OVERFLOW":
        action = "inspect_geometry"
        metric = {
            "id": "measured_utilization_pct",
            "actual": facts.get("measuredUtilizationPct"),
            "expected": facts.get("limitPct"),
            "operator": "<=",
        }
    affected = [
        key for key in plan["requestedSteps"] if key != name and key not in plan["completedSteps"]
    ]
    return finding(
        code, name, action, "home/flow.json", severity="blocker", affected=affected, metric=metric
    )


def _action(gate: str, name: str) -> str:
    if gate in _ACTIONS:
        return _ACTIONS[gate]
    if gate.startswith("artifact."):
        return "verify_artifacts"
    if "lec" in name.split("_"):
        return "check_equivalence"
    if name == "emir":
        return "review_power_model"
    if name == "antenna_check":
        return "review_antenna"
    return "review_gate"


def _severity(row: dict, gate: dict, step: str, key: str) -> str:
    if row.get("blocked") is True:
        return "blocker"
    if row.get("policy") == "warn":
        return "warning"
    if row.get("policy") == "block" and row.get("state") in ("failed", "unavailable"):
        return "blocker"
    if row.get("blocked") is False or row.get("state") == "warning":
        return "warning"
    if key in QOR_STEP_GATE_IDS.get(step, ()):
        policy = step_gate_policy(key, gate.get("state", ""), blocking=gate.get("blocking"))
        return "warning" if policy == "warn" else "blocker"
    return "review"


def _gate_findings(ws: Workspace, plan: dict, data: Measurements) -> list[dict]:
    result = scoped_checks(ws, plan, data)
    findings: list[dict] = []
    for (name, key), row in result.items():
        gate = data.gates.get((name, key), {})
        reported = row.get("state", gate.get("state"))
        checks = records(gate.get("metrics"))
        failure = next((check for check in checks if _violated(check)), None)
        if reported == "pass" and not row.get("blocked"):
            if not failure and gate.get("state") not in ("failed", "unavailable"):
                continue
            ws.issue("gate_conflict", key, name)
            if row.get("policy") == "block" or gate.get("blocking") is True:
                row = {**row, "state": "failed", "blocked": True}
        if reported == "unavailable":
            ws.issue("gate_unavailable", key, name)
        severity = _severity(row, gate, name, key)
        if severity == "review":
            ws.issue("policy_missing", key, name)
        code = "quality_gate" if severity == "blocker" else "advisory"
        if key.startswith("artifact."):
            code = "artifact_missing"
        if "conflict" in key:
            code = "evidence_conflict"
        findings.append(
            finding(
                code,
                name,
                _action(key, name),
                "home/qor_report.json"
                if row.get("origin") == "home/qor_report.json"
                else ("analysis/qor_summary.json" if gate else "home/checklist.json"),
                severity=severity,
                gate=key,
                metric=failure or (checks[0] if checks else None),
                affected=plan["blockedSteps"] if severity == "blocker" else [],
            )
        )
    return findings


def diagnose(ws: Workspace, plan: dict, execution: str, data: Measurements) -> list[dict]:
    findings = _gate_findings(ws, plan, data)
    if execution in ("failed", "cancelled", "resource_stopped"):
        findings.insert(0, _failed(ws, plan, execution))
    elif execution == "gate_blocked" and not any(f["severity"] == "blocker" for f in findings):
        findings.append(
            finding(
                "upstream_blocked",
                plan["failedStep"],
                "review_gate",
                "home/flow.json",
                severity="blocker",
                affected=plan["blockedSteps"],
            )
        )
    elif execution in ("partial", "unknown"):
        findings.append(finding("scope_incomplete", None, "verify_scope", plan["source"]))
    return sorted(findings, key=lambda row: _SEVERITY[row["severity"]])


def relate(findings: list[dict], timing: dict, parameters: dict) -> None:
    """Only point at parameters present in the current catalog, with no fixed recipe."""
    topics: dict[str, list[tuple[int, str]]] = {}
    for row in parameters["records"]:
        key = row["key"]
        scope, name = split_step_key(key)
        schema = lookup_schema(name)
        if (
            not schema
            or row["outputOnly"]
            or not row.get("firstAffected")
            or scope != row["step"]
            or not recommendation_allowed(key)
            or mapping(row.get("support")).get("recommendable") is False
        ):
            continue
        for index, subject in enumerate(schema.quality_topics):
            topics.setdefault(subject, []).append((index, key))
    for item in findings:
        action = item["action"]
        if action in ("review_setup_paths", "review_hold_paths"):
            side = "setup" if action == "review_setup_paths" else "hold"
            paths = [r for r in timing["paths"] if r["analysisType"] == side and r["slackNs"] < 0]
            if paths and min(paths, key=lambda row: row["slackNs"])["kind"] in (
                "input",
                "output",
                "io",
            ):
                item["action"] = "inspect_io_constraints"
                continue
        topic = {
            "review_setup_paths": "setup",
            "review_hold_paths": "hold",
            "inspect_drv": "drv",
            "inspect_geometry": "capacity" if item["code"] == "flow_failure" else "routing",
        }.get(action)
        if topic:
            item["relatedKeys"] = [key for _, key in sorted(topics.get(topic, []))][:16]
