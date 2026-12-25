"""Project the current successful ledger onto measured, unit-bearing values."""

import re
from pathlib import Path

from chipcompiler.analysis.qor.metric_registry import metric_range_violation
from chipcompiler.analysis.qor.metrics_contract import (
    QOR_METRICS_SCHEMA_VERSION,
    index_metric_records,
)
from chipcompiler.analysis.quality.evidence.values import MAX_ROWS, amount, percent
from chipcompiler.analysis.quality.files import MIB
from chipcompiler.analysis.quality.measurements import POWER, number
from chipcompiler.analysis.quality.measurements import unit as metric_unit
from chipcompiler.analysis.quality.reader import (
    Workspace,
    identifier,
    label,
    mapping,
    quantity,
    records,
)
from chipcompiler.data.artifacts.names import QOR_METRICS_PATH
from chipcompiler.data.types import StateEnum

# The UI transports metric maps through ordinary JavaScript objects.
_RESERVED = {
    "constructor",
    "prototype",
    "toString",
    "toLocaleString",
    "valueOf",
    "hasOwnProperty",
    "isPrototypeOf",
    "propertyIsEnumerable",
}
_METRIC = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,95}")


def published(ws: Workspace, name: str) -> Path | None:
    step = ws.step(name)
    return ws.step_dir(step) if step and ws.generation_ok(step) else None


def supported(ws: Workspace, name: str, payload: object) -> dict:
    """Keep legacy unversioned features, never interpret a newer wire schema as v1."""
    data = mapping(payload)
    if "schema_version" in data and quantity(data["schema_version"]) != 1:
        ws.issue("feature_version_unknown", "feature", name)
        return {}
    return data


def feature(ws: Workspace, name: str) -> dict:
    folder = published(ws, name)
    if not folder:
        return {}
    data = mapping(ws.read_json(folder / "feature" / f"{name}.step.json", limit=2 * MIB))
    state = mapping(data.get("run")).get("state")
    if not data or data.get("step", name) != name or state not in (None, StateEnum.Success):
        ws.issue("feature_unavailable", "feature", name)
        return {}
    return supported(ws, name, data)


def database(ws: Workspace, name: str) -> dict:
    folder = published(ws, name)
    if not folder:
        return {}
    return supported(ws, name, ws.read_json(folder / "feature" / f"{name}.db.json", limit=2 * MIB))


def _valid(metric: str, unit: str, value: int | float) -> bool:
    if not label(unit, limit=20):
        return False
    if not _METRIC.fullmatch(metric) or metric in _RESERVED:
        return False
    if (expected := metric_unit(metric)) and unit != expected:
        return False
    if unit == "count" and quantity(value) is None:
        return False
    if unit in ("um^2", "um", "uW", "fF", "MB", "s", "ohm") and value < 0:
        return False
    if unit == "%" and percent(value) is None:
        return False
    return metric_range_violation(metric, value) is None


def step_metrics(
    ws: Workspace, step: dict, units: dict[str, str], *, summary_only: bool = False
) -> dict:
    name = step["name"]
    directory = published(ws, name)
    if not directory:
        return {}
    data = mapping(ws.read_json(directory / QOR_METRICS_PATH, limit=2 * MIB))
    if not data:
        return {}
    if (
        quantity(data.get("schema_version")) != QOR_METRICS_SCHEMA_VERSION
        or data.get("step") != name
        or data.get("tool") != step.get("tool")
        or data.get("status") != "success"
    ):
        ws.issue("metric_source_mismatch", "qor_metrics", name)
        return {}
    rows = records(data.get("metrics"))
    index = index_metric_records(rows)
    if index.error:
        ws.issue("metric_invalid", "qor_metrics", name)
    values: dict[str, int | float] = {}
    unit_conflicts = {
        key
        for row in rows
        if isinstance(key := row.get("id"), str)
        and key in index.records
        and index.records[key].get("unit") != row.get("unit")
    }
    for key, row in index.records.items():
        unit = row.get("unit")
        value = number(row.get("value"))
        if key in index.conflicts or key in unit_conflicts:
            ws.issue("metric_conflict", "qor_metrics", name)
            continue
        if value is None:
            continue
        if (
            not isinstance(unit, str)
            or not _valid(key, unit, value)
            or units.get(key, unit) != unit
        ):
            ws.issue("metric_invalid", "qor_metrics", name)
            continue
        if len(values) >= MAX_ROWS:
            ws.issue("metric_limit", "qor_metrics", name)
            break
        values[key] = value
        units[key] = unit

    # 'std_cell_area' includes material inserted at Filler. Keep functional
    # demand and available row area separate instead of inferring logic growth.
    if not summary_only and "std_cell_area" in values:
        geometry = mapping(database(ws, name).get("Design Layout"))
        for key in ("std_cell_demand_area", "usable_row_area", "row_area"):
            if len(values) == MAX_ROWS:
                break
            area = amount(geometry.get(key))
            if area is not None and key not in values and units.get(key, "um^2") == "um^2":
                values[key] = area
                units[key] = "um^2"
    return values


def _feature_values(checks: dict, power: dict) -> dict[str, dict]:
    """Independent counterparts of cached metrics, with exactly the producer's units."""
    antenna = checks["antenna"]
    emir = power["emir"]
    dynamic, leakage = power["dynamicUw"], power["leakageUw"]
    return {
        "drc": {"drc_count": checks["drc"]["total"]},
        "lvs": {"lvs_count": checks["lvs"]["total"]},
        "antenna_check": {
            "antenna_violation_count": antenna["total"],
            "antenna_gate_pin_count": antenna["gatePins"],
            "antenna_signal_net_count": antenna["signalNets"],
        },
        "power_analysis": {
            "power_analysis_dynamic_uw": dynamic,
            "power_analysis_leakage_uw": leakage,
            # The displayed nominal total can be independently rounded by iPW.
            POWER: dynamic + leakage if dynamic is not None and leakage is not None else None,
        },
        "emir": {
            "emir_vdd_worst_drop_ratio": emir["vddWorstDropRatio"],
            "emir_vss_worst_bounce_ratio": emir["vssWorstBounceRatio"],
            "emir_ir_drop_ratio": emir["irDropRatio"],
            "emir_em_violation_count": emir["emViolations"],
            "emir_technology_is_synthetic": emir["synthetic"],
            "emir_exploratory": emir["exploratory"],
            "emir_em_coverage_percent": emir["emCoveragePercent"],
            "emir_pg_coverage_percent": emir["supplyCoveragePercent"],
        },
    }


def trajectory(
    ws: Workspace, checks: dict, power: dict, *, summary_only: bool
) -> tuple[list[dict], dict[str, str]]:
    expected = _feature_values(checks, power)
    stages: list[dict] = []
    units: dict[str, str] = {}
    for step in ws.steps:
        name, tool = step["name"], step.get("tool")
        if not identifier(tool):
            continue
        if len(stages) >= MAX_ROWS:
            ws.issue("stage_limit", "flow", name)
            break
        values = step_metrics(ws, step, units, summary_only=summary_only)
        for key, measured in expected.get(name, {}).items():
            if key in values and values[key] != measured:
                # In particular, older reports counted a bounded LVS preview.
                values.pop(key)
                code = "metric_source_mismatch" if measured is None else "metric_source_conflict"
                ws.issue(code, key, name)
        # Preserve ledger positions so the chart breaks at unmeasured steps.
        stages.append({"step": name, "tool": tool, "metrics": values})
    return stages, {key: units[key] for stage in stages for key in stage["metrics"]}
