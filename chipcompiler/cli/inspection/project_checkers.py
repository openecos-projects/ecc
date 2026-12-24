from math import isfinite
from pathlib import Path

from chipcompiler.analysis.qor.metric_registry import METRIC_REGISTRY
from chipcompiler.cli.core.output import flow_step_status
from chipcompiler.cli.inspection.project_artifacts import read_workspace_artifact
from chipcompiler.data import LEC_STEP_TOOLS
from chipcompiler.data.step import STEP_TOOLS, StepDirectories, recorded_step_directory
from chipcompiler.data.types import ADVISORY_FLOW_STEPS
from chipcompiler.engine.snapshot.limits import CHECKLIST_READ_MAX_BYTES

_CHECKER_METRICS = {
    "drc": ("drc_count",),
    "antenna_check": (
        "antenna_violation_count",
        "antenna_signal_net_count",
        "antenna_gate_pin_count",
    ),
    "emir": ("emir_ir_drop_ratio", "emir_em_violation_count"),
    "power_analysis": ("power_analysis_dynamic_uw", "power_analysis_leakage_uw"),
    "lvs": ("lvs_count",),
    "sta": ("sta_setup_violation_count", "sta_hold_violation_count"),
}


def checker_evidence(
    root: Path, step: dict, design: str, *, directories: StepDirectories | None = None
) -> dict:
    record = {
        "availability": "not_verified",
        "verdict": "unknown",
        "has_violations": None,
        "violation_count": None,
        "counts": {},
        "source": None,
    }
    if step["name"] in ADVISORY_FLOW_STEPS:
        record["advisory"] = True
    if flow_step_status(step["state"]) != "success":
        return record
    name, tool = step["name"], step["tool"]
    # Checker evidence is only read for the tool each step canonically runs.
    if name in STEP_TOOLS and tool not in LEC_STEP_TOOLS and STEP_TOOLS[name] != tool:
        record["availability"] = "unsupported_tool"
        return record
    try:
        if "directory" in step or (directories is not None and name not in directories.by_step):
            directory = recorded_step_directory(step)
        else:
            directory = (directories or StepDirectories.at(root)).name(name)
    except ValueError:
        record["availability"] = "invalid"
        return record
    step_root = root / directory
    metric_ids = _CHECKER_METRICS.get(name)
    if metric_ids is None:
        if tool in LEC_STEP_TOOLS:
            return _lec_evidence(root, step_root, name, design, record)
        record["availability"] = "not_applicable"
        return record
    path = step_root / "analysis" / "qor_metrics.json"
    record["source"] = str(path)
    result = read_workspace_artifact(root, path, CHECKLIST_READ_MAX_BYTES)
    record["availability"] = result.status
    if result.status != "available":
        return record
    payload = result.data
    if payload is None:
        record["availability"] = "invalid"
        return record
    if (
        payload.get("schema_version") != 3
        or payload.get("step") != name
        or payload.get("tool") != tool
        or payload.get("status") != "success"
        or not isinstance(payload.get("metrics"), list)
    ):
        record["availability"] = "invalid"
        return record
    integrity = payload.get("integrity", {})
    if not isinstance(integrity, dict) or not isinstance(
        integrity.get("invalid_metric_source_ids", []), list
    ):
        record["availability"] = "invalid"
        return record
    values = {}
    for metric_id in metric_ids:
        if metric_id in integrity.get("invalid_metric_source_ids", []):
            record["availability"] = "invalid"
            return record
        candidates = [
            metric
            for metric in payload["metrics"]
            if isinstance(metric, dict) and metric.get("id") == metric_id
        ]
        if len(candidates) != 1:
            continue
        metric = candidates[0]
        if metric.get("unit") != METRIC_REGISTRY[metric_id][0]:
            record["availability"] = "invalid"
            return record
        value = metric.get("value")
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not isfinite(value))
            or value < 0
            or (metric.get("unit") == "count" and int(value) != value)
        ):
            record["availability"] = "invalid"
            return record
        values[metric_id] = value
    counts = {
        key: int(value) for key, value in values.items() if METRIC_REGISTRY[key][0] == "count"
    }
    record["counts"] = counts
    if name in {"emir", "power_analysis"}:
        record["measurements"] = values
    if not values:
        record["availability"] = (
            "missing_measurement" if name in {"emir", "power_analysis"} else "missing_count"
        )
        return record
    complete = len(values) == len(metric_ids)
    record["availability"] = "available" if complete else "partial"
    if name == "power_analysis":
        record["verdict"] = "measured"
        return record
    if name == "antenna_check":
        violations = counts.get("antenna_violation_count")
        covered = bool(
            counts.get("antenna_gate_pin_count") and counts.get("antenna_signal_net_count")
        )
        if not covered and not violations:
            record["availability"] = "not_verified"
            return record
        record["violation_count"] = violations
        violated = bool(violations)
    else:
        # emir_ir_drop_ratio is the worst-case aggregate of VDD IR drop and VSS
        # ground bounce (max of the two). Rail-specific values are available in
        # EmirFacts (vdd_worst_drop_pct, vss_worst_bounce_pct).
        violated = (
            any(count > 0 for count in counts.values())
            or values.get("emir_ir_drop_ratio", 0) > 0.05
        )
    record["has_violations"] = True if violated else False if complete else None
    record["verdict"] = "violated" if violated else "clean" if complete else "unknown"
    if len(metric_ids) == 1:
        record["violation_count"] = counts[metric_ids[0]]
    return record


def _lec_evidence(root: Path, step_root: Path, name: str, design: str, record: dict) -> dict:
    path = step_root / "output" / f"{design}_{name}_result.json"
    record["source"] = str(path)
    result = read_workspace_artifact(root, path, CHECKLIST_READ_MAX_BYTES)
    record["availability"] = result.status
    if result.status != "available" or result.data is None:
        return record
    if result.data.get("status") == "proven":
        record["verdict"] = "proven_saved"
    else:
        record["availability"] = "not_verified"
    return record
