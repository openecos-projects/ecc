from pathlib import Path

from chipcompiler.analysis.qor.evidence import feature_data
from chipcompiler.analysis.qor.physical import LA_FIELDS
from chipcompiler.analysis.qor.summary_contract import (
    is_supported_summary,
    summary_gates,
    summary_quality_status,
)
from chipcompiler.data.step import StepDirectories, StepMetrics
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.builder import QOR_METRICS_FILENAME, QOR_SUMMARY_FILENAME
from chipcompiler.tools.ecc.measurements.expectations import (
    QOR_ANALYSIS_REVISION,
    QOR_EXPECTED_METRICS_BY_STEP,
)
from chipcompiler.tools.ecc.measurements.records import build_qor_metrics_payload
from chipcompiler.tools.ecc.measurements.sources import _metric_feature_source
from chipcompiler.tools.ecc.qor_gates import (
    build_step_quality_gates as _quality_gates,
)
from chipcompiler.tools.ecc.qor_gates import (
    is_feature_source as _is_feature_source,
)
from chipcompiler.tools.ecc.qor_gates import (
    qor_number as _qor_number,
)
from chipcompiler.utility import json_read

from ..execution.antenna import read_antenna_check, unverified_antenna_zero


def _is_blocking_qor_record(record: dict) -> bool:
    metric_name = record.get("id")
    value = _qor_number(record.get("value"))
    if value is None:
        return False

    if metric_name in {
        "drc_count",
        "lvs_count",
        "antenna_violation_count",
        "route_dr_total_violation_count",
        "route_la_total_overflow",
        "rcx_spef_parse_failure_count",
        "sta_setup_violation_count",
        "sta_hold_violation_count",
        "harden_artifact_missing_count",
    }:
        return value > 0

    if metric_name in {
        "sta_setup_wns",
        "sta_setup_tns",
        "sta_hold_wns",
        "sta_hold_tns",
    }:
        return value < 0

    return False


def _qor_evidence(
    source=None,
    operator: str | None = None,
    threshold=None,
    diagnosis: str | None = None,
    availability: str | None = None,
) -> dict:
    evidence = {}
    if _is_feature_source(source) or isinstance(source, dict):
        evidence["source"] = source
    if operator is not None:
        evidence["expected"] = {"operator": operator, "value": threshold}
    if diagnosis:
        evidence["diagnosis"] = diagnosis
    if availability:
        evidence["availability"] = availability
    return evidence


def _qor_expectation_diagnosis(metric_name: str, value, operator: str, threshold) -> str:
    return f"Observed {metric_name} = {value}; required condition is {operator} {threshold}."


def _qor_blocking_issue(record: dict) -> dict | None:
    if not _is_blocking_qor_record(record):
        return None

    metric_name = record.get("id")
    if not isinstance(metric_name, str):
        return None
    operator, threshold = ("not_applicable", None)
    value = record.get("value")
    return {
        "metric_id": metric_name,
        "display_name": record.get("display_name", metric_name),
        "value": value,
        "reason": "Removed V3 QoR blocker; use the V4 quality gates instead.",
        "evidence": _qor_evidence(
            source=record.get("source"),
            operator=operator,
            threshold=threshold,
            diagnosis=_qor_expectation_diagnosis(
                metric_name,
                value,
                operator,
                threshold,
            ),
        ),
    }


def _qor_missing_metrics(step: WorkspaceStep, records: list[dict]) -> list[str]:
    expected_metrics = QOR_EXPECTED_METRICS_BY_STEP.get(step.name, [])
    if step.name == StepEnum.ROUTING.value:
        data = feature_data(step, getattr(step.feature, "step", None) or "")
        route = data.get("routing") if isinstance(data, dict) else None
        status = route.get("stage_measured") if isinstance(route, dict) else None
        if isinstance(status, dict) and status.get("LA") is False:
            expected_metrics = [key for key in expected_metrics if key not in LA_FIELDS]
    available_metrics = {
        record.get("id") for record in records if isinstance(record.get("id"), str)
    }
    return [metric_name for metric_name in expected_metrics if metric_name not in available_metrics]


def _qor_missing_metric_record(step: WorkspaceStep, metric_name: str) -> dict:
    source = _metric_feature_source(step, metric_name)
    if source is None or not _is_feature_source(source):
        diagnosis = f"No current feature source is configured for required metric {metric_name}."
        availability = "source_unconfigured"
    else:
        step_directory = step.directory
        feature_file = Path(step_directory) / source["path"] if step_directory is not None else None
        selector = source["selector"] or "the metric extraction input"
        if feature_file is None or not feature_file.is_file():
            diagnosis = (
                f"Required feature file {source['path']} is missing; cannot read "
                f"{selector} for {metric_name}."
            )
            availability = "source_file_missing"
        else:
            diagnosis = (
                f"Required field {selector} is absent or non-numeric in "
                f"{source['path']}; metric {metric_name} was not produced."
            )
            availability = "source_field_missing"
            if metric_name == "antenna_violation_count" and (
                message := unverified_antenna_zero(read_antenna_check(feature_file))
            ):
                diagnosis = message
                availability = "not_verified"
    return {
        "metric_id": metric_name,
        "reason": diagnosis,
        "evidence": _qor_evidence(
            source=source,
            diagnosis=diagnosis,
            availability=availability,
        ),
    }


def _workspace_step_completed(workspace: Workspace, step_name: str) -> bool:
    flow = getattr(workspace, "flow", None)
    if flow is None or not flow.steps():
        return True
    flow_step = flow.get_step(step_name)
    if flow_step is None:
        return False
    return flow_step.get("state") == StateEnum.Success.value


def _harden_signoff_source(workspace: Workspace, source_step: str) -> dict:
    summary_path = (
        StepDirectories.of(workspace).path(source_step) / "analysis" / QOR_SUMMARY_FILENAME
    )
    summary = json_read(summary_path)
    available = is_supported_summary(summary) and summary_quality_status(summary) is not None
    hard_gates = summary_gates(summary) if available else []
    return {
        "step": source_step,
        "flow_completed": _workspace_step_completed(workspace, source_step),
        "available": available,
        "status": summary_quality_status(summary) if available else None,
        "hard_gates": hard_gates if isinstance(hard_gates, list) else [],
    }


def _harden_source_passed(source: dict, required_hard_gates: tuple[str, ...]) -> bool:
    if not source["flow_completed"] or not source["available"]:
        return False
    if source["status"] != "pass":
        return False
    if len(required_hard_gates) == 0:
        return True

    gates = {
        gate.get("id"): gate
        for gate in source["hard_gates"]
        if isinstance(gate, dict) and isinstance(gate.get("id"), str)
    }
    return all(gates.get(gate_id, {}).get("state") == "pass" for gate_id in required_hard_gates)


def _harden_source_reason(source: dict, label: str) -> str:
    if not source["flow_completed"]:
        return f"{label} flow is not completed."
    if not source["available"]:
        return f"{label} QoR summary is missing."
    if source["status"] != "pass":
        return f"{label} QoR summary is {source['status']}."
    return f"{label} QoR hard gates are incomplete."


def _harden_qor_signoff(workspace: Workspace, records: list[dict]) -> dict:
    sources = []
    hard_gates = []
    blocking_issues = []
    records_by_id = {
        record.get("id"): record for record in records if isinstance(record.get("id"), str)
    }

    values = {record.get("id"): _qor_number(record.get("value")) for record in records}
    artifact_missing_count = values.get("harden_artifact_missing_count")
    artifacts_complete = artifact_missing_count == 0
    package_complete = artifacts_complete
    hard_gates.append(
        {
            "id": "final_package_complete",
            "passed": package_complete,
            "metric": "harden_artifact_missing_count",
            "threshold": 0,
            "actual": artifact_missing_count,
            "evidence": _qor_evidence(
                source=records_by_id.get("harden_artifact_missing_count", {}).get("source"),
                operator="==",
                threshold=0,
                diagnosis=_qor_expectation_diagnosis(
                    "harden_artifact_missing_count",
                    artifact_missing_count,
                    "==",
                    0,
                ),
            ),
        }
    )
    if not artifacts_complete:
        diagnosis = _qor_expectation_diagnosis(
            "harden_artifact_missing_count",
            artifact_missing_count,
            "==",
            0,
        )
        blocking_issues.append(
            {
                "metric_id": "final_package_complete",
                "display_name": "Final Package Complete",
                "value": artifact_missing_count,
                "reason": "Harden output artifacts are missing.",
                "evidence": _qor_evidence(
                    source=records_by_id.get("harden_artifact_missing_count", {}).get("source"),
                    operator="==",
                    threshold=0,
                    diagnosis=diagnosis,
                ),
            }
        )

    return {
        "sources": sources,
        "hard_gates": hard_gates,
        "blocking_issues": blocking_issues,
        "missing_sources": [
            source["id"]
            for source in sources
            if not source["available"] or not source["flow_completed"]
        ],
    }


def _sta_qor_hard_gates(records: list[dict]) -> list[dict]:
    values = {record.get("id"): _qor_number(record.get("value")) for record in records}
    records_by_id = {
        record.get("id"): record for record in records if isinstance(record.get("id"), str)
    }
    gate_specs = (
        ("sta_setup_wns_clean", "sta_setup_wns", ">=", 0.0, lambda value: value >= 0),
        ("sta_setup_tns_clean", "sta_setup_tns", ">=", 0.0, lambda value: value >= 0),
        (
            "sta_setup_violation_free",
            "sta_setup_violation_count",
            "==",
            0.0,
            lambda value: value == 0,
        ),
        ("sta_hold_wns_clean", "sta_hold_wns", ">=", 0.0, lambda value: value >= 0),
        ("sta_hold_tns_clean", "sta_hold_tns", ">=", 0.0, lambda value: value >= 0),
        (
            "sta_hold_violation_free",
            "sta_hold_violation_count",
            "==",
            0.0,
            lambda value: value == 0,
        ),
    )
    hard_gates = []
    for gate_id, metric, operator, threshold, predicate in gate_specs:
        actual = values.get(metric)
        hard_gates.append(
            {
                "id": gate_id,
                "passed": actual is not None and predicate(actual),
                "metric": metric,
                "threshold": threshold,
                "actual": actual,
                "evidence": _qor_evidence(
                    source=records_by_id.get(metric, {}).get("source"),
                    operator=operator,
                    threshold=threshold,
                    diagnosis=_qor_expectation_diagnosis(
                        metric,
                        actual,
                        operator,
                        threshold,
                    ),
                ),
            }
        )

    expected_count = values.get("sta_expected_corner_count")
    actual_count = values.get("sta_corner_count")
    hard_gates.append(
        {
            "id": "sta_corner_coverage_complete",
            "kind": "coverage",
            "passed": (
                expected_count is not None and expected_count > 0 and actual_count == expected_count
            ),
            "metric": "sta_corner_count",
            "threshold": expected_count,
            "actual": actual_count,
            "evidence": _qor_evidence(
                source=records_by_id.get("sta_corner_count", {}).get("source"),
                operator="==",
                threshold=expected_count,
                diagnosis=_qor_expectation_diagnosis(
                    "sta_corner_count",
                    actual_count,
                    "==",
                    expected_count,
                ),
            ),
        }
    )
    return hard_gates


def _signoff_readiness(step: WorkspaceStep) -> dict | None:
    if step.name not in {StepEnum.RCX.value, StepEnum.STA.value}:
        return None
    feature = feature_data(step, getattr(step.feature, "step", "") or "")
    feature_key = "rcx" if step.name == StepEnum.RCX.value else "sta"
    facts = feature.get(feature_key) if isinstance(feature, dict) else None
    signoff_metrics = facts.get("signoff_metrics") if isinstance(facts, dict) else None
    if not isinstance(signoff_metrics, dict):
        return {
            "status": "unavailable",
            "score_eligible": False,
            "reason_codes": [f"{feature_key}_signoff_metrics_unavailable"],
            "groups": [],
            "ocv": {"status": "unavailable"},
        }

    coverage = signoff_metrics.get("coverage")
    coverage = coverage if isinstance(coverage, dict) else {}
    coverage_status = coverage.get("status", "unavailable")
    groups = [
        {
            "id": f"{feature_key}_corner_coverage"
            if feature_key == "rcx"
            else "sta_signoff_coverage",
            "status": coverage_status,
            "gate": True,
        }
    ]
    if feature_key == "rcx":
        parse_status = (
            "incomplete"
            if _qor_number(coverage.get("unparseable_count")) not in (None, 0)
            else coverage_status
        )
        groups.extend(
            (
                {"id": "rcx_parse_health", "status": parse_status, "gate": True},
                {
                    "id": "rcx_parasitic_envelope",
                    "status": (
                        signoff_metrics.get("parasitic_envelope", {}).get("status", "unavailable")
                        if isinstance(signoff_metrics.get("parasitic_envelope"), dict)
                        else "unavailable"
                    ),
                    "gate": False,
                },
            )
        )
    else:
        for group_id, key, gate in (
            ("sta_setup_closure", "setup", True),
            ("sta_hold_closure", "hold", True),
            ("sta_frequency_margin", "frequency", False),
        ):
            group = signoff_metrics.get(key)
            groups.append(
                {
                    "id": group_id,
                    "status": (
                        group.get("status", "unavailable")
                        if isinstance(group, dict)
                        else "unavailable"
                    ),
                    "gate": gate,
                }
            )

    gate_statuses = [group["status"] for group in groups if group["gate"]]
    if any(status == "blocked" for status in gate_statuses):
        status = "blocked"
    elif any(status == "incomplete" for status in gate_statuses):
        status = "incomplete"
    elif gate_statuses and all(status == "unavailable" for status in gate_statuses):
        status = "unavailable"
    elif gate_statuses and all(status == "pass" for status in gate_statuses):
        status = "pass"
    else:
        status = "incomplete"

    reason_codes = []
    if status == "unavailable":
        reason_codes.append(f"{feature_key}_signoff_not_configured")
    if _qor_number(coverage.get("missing_count")) not in (None, 0):
        reason_codes.append(f"{feature_key}_corner_summary_missing")
    if _qor_number(coverage.get("unparseable_count")) not in (None, 0):
        reason_codes.append(f"{feature_key}_corner_summary_unparseable")
    if feature_key == "sta":
        if any(
            group["id"] == "sta_setup_closure" and group["status"] == "blocked" for group in groups
        ):
            reason_codes.append("sta_setup_closure_failed")
        if any(
            group["id"] == "sta_hold_closure" and group["status"] == "blocked" for group in groups
        ):
            reason_codes.append("sta_hold_closure_failed")
    return {
        "status": status,
        "score_eligible": status == "pass",
        "reason_codes": reason_codes,
        "groups": groups,
        "ocv": {"status": "unavailable"},
    }


def build_qor_summary_payload(
    workspace: Workspace,
    step: WorkspaceStep,
    step_metrics: StepMetrics,
    *,
    qor_metrics: dict | None = None,
) -> dict:
    if qor_metrics is None:
        qor_metrics = build_qor_metrics_payload(
            workspace=workspace,
            step=step,
            step_metrics=step_metrics,
        )
    records = qor_metrics["metrics"]
    dimensions = {}
    for record in records:
        dimension = record.get("category", "unknown")
        dimensions.setdefault(dimension, {"metric_count": 0})
        dimensions[dimension]["metric_count"] += 1

    missing_metrics = _qor_missing_metrics(step, records)
    integrity = qor_metrics.get("integrity")
    invalid_metric_source_ids = set(
        integrity.get("invalid_metric_source_ids", []) if isinstance(integrity, dict) else []
    )
    analysis_status = (
        "valid"
        if records and not missing_metrics and not invalid_metric_source_ids
        else "incomplete"
    )
    gates = _quality_gates(step, records, workspace)
    blocking_gates = [gate for gate in gates if gate.get("blocking", True)]
    if any(gate["state"] == "failed" for gate in blocking_gates):
        quality_status = "blocked"
    elif any(gate["state"] == "unavailable" for gate in blocking_gates):
        quality_status = "incomplete"
    else:
        quality_status = "pass"

    return {
        "schema_version": 4,
        "analysis_revision": QOR_ANALYSIS_REVISION,
        "tool": step.tool,
        "step": step.name,
        "design": workspace.design.name,
        "analysis_status": analysis_status,
        "quality_status": quality_status,
        "metric_count": len(records),
        "dimensions": dimensions,
        "gates": gates,
        "missing_metrics": [
            _qor_missing_metric_record(step, metric_id)
            if metric_id not in invalid_metric_source_ids
            else {
                "metric_id": metric_id,
                "reason": (
                    f"Metric {metric_id} resolved outside the current step feature "
                    "directory and was rejected."
                ),
                "evidence": _qor_evidence(
                    diagnosis=(
                        f"Metric {metric_id} resolved outside the current step feature "
                        "directory and was rejected."
                    ),
                    availability="invalid_source",
                ),
            }
            for metric_id in missing_metrics
        ],
        "metrics_file": QOR_METRICS_FILENAME,
    }
