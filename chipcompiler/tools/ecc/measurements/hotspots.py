from chipcompiler.data.step import StepMetrics
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.measurements.expectations import (
    QOR_ANALYSIS_REVISION,
    QOR_HOTSPOT_METRIC_HINTS,
)
from chipcompiler.tools.ecc.measurements.records import (
    _drc_rule_layer_hotspot_records,
    build_qor_metrics_payload,
)
from chipcompiler.tools.ecc.qor_gates import (
    qor_number as _qor_number,
)


def _qor_hotspot_record(record: dict) -> dict | None:
    metric_name = record.get("id")
    if not isinstance(metric_name, str):
        return None
    hint = QOR_HOTSPOT_METRIC_HINTS.get(metric_name)
    if hint is None:
        return None

    value = _qor_number(record.get("value"))
    if value is None or value <= 0:
        return None

    return {
        "kind": hint["kind"],
        "severity": hint["severity"],
        "metric_id": metric_name,
        "display_name": record.get("display_name", metric_name),
        "value": record.get("value"),
        "unit": record.get("unit"),
        "category": record.get("category"),
        "source": record.get("source"),
        "description": hint["description"],
    }


def build_qor_hotspots_payload(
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
    hotspots = []

    for record in qor_metrics["metrics"]:
        hotspot = _qor_hotspot_record(record)
        if hotspot is not None:
            hotspots.append(hotspot)

    if step.name == StepEnum.DRC.value:
        hotspots.extend(_drc_rule_layer_hotspot_records(step))

    return {
        "schema_version": 3,
        "analysis_revision": QOR_ANALYSIS_REVISION,
        "tool": step.tool,
        "step": step.name,
        "design": workspace.design.name,
        "hotspots": hotspots,
    }
