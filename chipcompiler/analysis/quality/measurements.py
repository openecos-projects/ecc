"""Current-generation metrics and gate evidence. Never call a solver to fill gaps."""

import math
from dataclasses import dataclass, field

from chipcompiler.analysis.qor.metric_registry import METRIC_REGISTRY, metric_range_violation
from chipcompiler.analysis.qor.metrics_contract import (
    QOR_METRICS_SCHEMA_VERSION,
    index_metric_records,
)
from chipcompiler.analysis.qor.physical import count, lvs_count
from chipcompiler.analysis.qor.summary_contract import is_supported_summary, summary_gates
from chipcompiler.data.artifacts.names import QOR_METRICS_PATH, QOR_SUMMARY_PATH
from chipcompiler.data.types import LEGACY_TOOL_NAMES, RETIRED_FLOW_STEPS, StepEnum, ToolName

from .reader import Workspace, identifier, label, mapping, quantity, records

# Keep quality projections separate from the existing QoR score registry.
# The power metric is the recorded sum of dynamic and leakage, not the
# independently rounded tool display total or a synthesis estimate.
POWER = "power_analysis_computed_total_uw"
_PHYSICAL = (StepEnum.PLACEMENT, StepEnum.CTS, StepEnum.ROUTING)
_PRE_FILL = (*_PHYSICAL, *RETIRED_FLOW_STEPS)
_AREA = {"std_cell_area": "active_std_cell_area", "std_cell_count": "active_std_cell_count"}
_ACTIONS = ("added_instances", "removed_instances", "changed_masters")
_LEGACY_ACTIONS = {f"timing_optimization_{name}": f"sizer_{name}" for name in _ACTIONS}
QUALITY_METRICS = {
    **METRIC_REGISTRY,
    POWER: ("uW", "lower_is_better"),
    "active_std_cell_area": ("um^2", "lower_is_better"),
    "active_std_cell_count": ("count", "trend_only"),
    **{f"{step}_{name}": ("count", "trend_only") for step in _PHYSICAL for name in _ACTIONS},
    **{name: ("count", "trend_only") for name in _LEGACY_ACTIONS.values()},
}


def _projection(step: dict, key: str) -> str | None:
    name, tool = step["name"], step.get("tool")
    if key in METRIC_REGISTRY or (name == StepEnum.POWER_ANALYSIS and key == POWER):
        return key
    if name in _PRE_FILL and key in _AREA:
        return _AREA[key]
    if name in _PHYSICAL and tool == ToolName.PLACEOPT:
        return key if key.startswith(f"{name}_") and key in QUALITY_METRICS else None
    if name == "timing_optimization" and isinstance(tool, str) and tool in LEGACY_TOOL_NAMES:
        return _LEGACY_ACTIONS.get(key)
    return None


def number(raw: object) -> int | float | None:
    if (
        isinstance(raw, (int, float))
        and not isinstance(raw, bool)
        and abs(raw) < 2**53
        and math.isfinite(raw)
    ):
        return raw
    return None


def unit(key: str) -> str:
    return QUALITY_METRICS.get(key, ("", ""))[0]


def measured_number(key: str, raw: object) -> int | float | None:
    """Apply the same metric domain to reports, comparisons and the index."""
    value = number(raw)
    canonical = unit(key)
    if (
        value is None
        or not canonical
        or metric_range_violation(key, value)
        or (canonical in ("uW", "um^2", "count") and value < 0)
        or (canonical == "count" and int(value) != value)
    ):
        return None
    return value


@dataclass
class Measurements:
    values: dict[str, int | float] = field(default_factory=dict)
    gates: dict[tuple[str, str], dict] = field(default_factory=dict)
    invalid_steps: set[str] = field(default_factory=set)
    revisions: dict[str, str] = field(default_factory=dict)
    metric_sources: dict[str, str] = field(default_factory=dict)


def _metrics(ws: Workspace, step: dict, metrics: dict, result: Measurements) -> None:
    raw = metrics.get("metrics")
    if not isinstance(raw, list):
        ws.issue("metric_invalid", "qor_metrics", step["name"])
        return
    index = index_metric_records(raw)
    if index.error:
        ws.issue("metric_invalid", "qor_metrics", step["name"])
    conflicts = set(index.conflicts)
    for row in records(raw):
        key = row.get("id")
        if (
            identifier(key)
            and key in index.records
            and row.get("unit") != index.records[key].get("unit")
        ):
            conflicts.add(key)
    for recorded, row in index.records.items():
        key = _projection(step, recorded)
        if not key or not unit(key):
            continue
        if recorded in conflicts:
            result.values.pop(key, None)
            result.metric_sources.pop(key, None)
            ws.issue("metric_source_conflict", key, step["name"])
            continue
        value = measured_number(key, row.get("value"))
        if value is None or row.get("unit") != unit(key):
            ws.issue("metric_invalid", key, step["name"])
            continue
        result.values[key] = value
        result.metric_sources[key] = step["name"] + "/" + (label(row.get("scope")) or "unknown")


def _physical_count(ws: Workspace, step: dict, values: dict) -> None:
    """Legacy precalculated counts can be lengths of bounded marker previews."""
    name = step["name"]
    folder = ws.step_dir(step)
    if name not in ("lvs", "drc") or folder is None:
        return
    feature = mapping(ws.read_json(folder / "feature" / f"{name}.step.json"))
    if name == "lvs":
        payload = lvs_count(feature)
        total = payload[0] if payload else None
    else:
        total = count(mapping(feature.get("drc")).get("number"))
    key = f"{name}_count"
    if number(total) is not None:
        if key in values and values[key] != total:
            ws.issue("metric_source_conflict", key, name)
        values[key] = total
    elif key in values:
        ws.issue("count_unverified", key, name)
        del values[key]


def measure(ws: Workspace) -> Measurements:
    result = Measurements()
    for step in ws.steps:
        if step.get("state") != "Success":
            continue
        folder = ws.step_dir(step)
        name = step["name"]
        if not ws.generation_ok(step) or folder is None:
            result.invalid_steps.add(name)
            continue
        # Area and cell count represent one measured pre-filler stage.
        # Never combine the last area with the cell count of an earlier stage.
        if name in _PRE_FILL:
            for area_key in _AREA.values():
                result.values.pop(area_key, None)
                result.metric_sources.pop(area_key, None)
        metrics = mapping(ws.read_json(folder / QOR_METRICS_PATH))
        summary = mapping(ws.read_json(folder / QOR_SUMMARY_PATH))
        if (
            metrics.get("step") == name
            and metrics.get("status") == "success"
            and type(metrics.get("schema_version")) is int
            and metrics.get("schema_version") == QOR_METRICS_SCHEMA_VERSION
            and metrics.get("tool") == step.get("tool")
        ):
            _metrics(ws, step, metrics, result)
            revision = metrics.get("analysis_revision")
            if identifier(revision):
                result.revisions[name] = revision
        elif metrics or ws._stat(folder / QOR_METRICS_PATH) is not None:
            ws.issue("metric_invalid", "qor_metrics", name)
        if (
            is_supported_summary(summary)
            and summary.get("step") == name
            and summary.get("analysis_status") == "valid"
            and summary.get("tool") == step.get("tool")
        ):
            expected = quantity(summary.get("metric_count"))
            observed = len(records(metrics.get("metrics")))
            if expected and not observed:
                ws.issue("metrics_missing", "qor_metrics", name)
            elif expected is not None and expected != observed:
                ws.issue("metric_count_conflict", "qor_metrics", name)
            if (
                metrics
                and "analysis_revision" in summary
                and metrics.get("analysis_revision") != summary.get("analysis_revision")
            ):
                ws.issue("metric_revision_conflict", "qor_metrics", name)
            for gate in summary_gates(summary):
                key = gate.get("id")
                if identifier(key):
                    existing = result.gates.get((name, key))
                    if existing is not None and existing != gate:
                        ws.issue("gate_conflict", key, name)
                        if existing.get("state") == "failed" or gate.get("state") == "pass":
                            continue
                    result.gates[(name, key)] = gate
        elif summary or ws._stat(folder / QOR_SUMMARY_PATH) is not None:
            ws.issue("metric_invalid", "qor_summary", name)
        _physical_count(ws, step, result.values)
    return result
