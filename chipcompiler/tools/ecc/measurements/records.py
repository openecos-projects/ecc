from chipcompiler.analysis.qor.evidence import feature_data, local_feature
from chipcompiler.analysis.qor.physical import (
    DR_FIELDS,
    LA_FIELDS,
    lvs_count,
    route_values,
    wire_scale,
)
from chipcompiler.analysis.qor.sta import target_frequency_record
from chipcompiler.data.step import StepMetrics
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.measurements.catalog import QOR_METRIC_MAP
from chipcompiler.tools.ecc.measurements.expectations import (
    _POWER_ANALYSIS_METRIC_NAMES,
    QOR_ANALYSIS_REVISION,
)
from chipcompiler.tools.ecc.measurements.physical import _design_dbu, _scaled_qor_number
from chipcompiler.tools.ecc.measurements.roles import (
    _metric_analysis_group_and_rating,
    _metric_scope_and_roles,
    _normalise_feature_paths,
    _relative_step_path,
    _sta_corner_context,
    _sta_qor_record_corner,
)
from chipcompiler.tools.ecc.measurements.sources import (
    _metric_feature_source,
    _run_feature_qor_records,
    _timing_constraint_context,
)
from chipcompiler.tools.ecc.phase_metrics import phase_details, phase_records
from chipcompiler.tools.ecc.qor_detail_facts import database_fact_summary, lvs_detail_summary
from chipcompiler.tools.ecc.qor_gates import (
    is_feature_source as _is_feature_source,
)
from chipcompiler.tools.ecc.qor_gates import (
    qor_number as _qor_number,
)
from chipcompiler.utility import json_read

from ..execution.antenna import read_antenna_check, unverified_antenna_zero


def _drc_rule_display_name(rule: str) -> str:
    characters = []
    for index, character in enumerate(rule):
        previous = rule[index - 1] if index else ""
        if character.isupper() and (previous.islower() or previous.isdigit()):
            characters.append(" ")
        characters.append(character)

    return " ".join("".join(characters).replace("_", " ").replace("-", " ").split())


def _drc_rule_layer_hotspot_records(step: WorkspaceStep) -> list[dict]:
    feature_path = getattr(step.feature, "step", None)
    if feature_path is None:
        return []

    feature = feature_data(step, feature_path)
    if not isinstance(feature, dict):
        return []
    drc = feature.get("drc")
    if not isinstance(drc, dict):
        return []
    distribution = drc.get("distribution")
    if not isinstance(distribution, dict):
        return []

    records = []
    for raw_rule, rule_data in distribution.items():
        if not isinstance(raw_rule, str) or not raw_rule.strip():
            continue
        if not isinstance(rule_data, dict):
            continue
        layers = rule_data.get("layers")
        if not isinstance(layers, dict):
            continue

        for raw_layer, layer_data in layers.items():
            if not isinstance(raw_layer, str) or not raw_layer.strip():
                continue
            if not isinstance(layer_data, dict):
                continue
            value = _qor_number(layer_data.get("number"))
            if value is None or value <= 0:
                continue
            records.append((raw_rule, raw_layer, value))

    records.sort(key=lambda item: (-float(item[2]), item[0], item[1]))
    source_file = _relative_step_path(step, feature_path)
    hotspots = []
    for raw_rule, raw_layer, value in records[:10]:
        display_rule = _drc_rule_display_name(raw_rule)
        hotspots.append(
            {
                "kind": "drc_rule_layer",
                "severity": "critical",
                "metric_id": f"drc:{raw_rule}:{raw_layer}",
                "display_name": f"{display_rule} - {raw_layer}",
                "value": value,
                "unit": "count",
                "category": "clock_robustness_dfm",
                "source": {
                    "kind": "feature",
                    "path": source_file,
                    "selector": f"/drc/distribution/{raw_rule}/layers/{raw_layer}",
                },
                "description": f"{value} DRC violations: {display_rule} on {raw_layer}.",
            }
        )
    return hotspots


def _qor_detail_records(step: WorkspaceStep, step_metrics: StepMetrics) -> list[dict]:
    details = []
    database_path = getattr(step.feature, "db", None)
    database_summary = database_fact_summary(local_feature(step, database_path))
    database_source = _relative_step_path(step, database_path)
    if database_summary is not None and database_source is not None:
        details.append(
            {
                "id": "database_facts",
                "presentation": "database_facts",
                "summary": database_summary,
                "feature_source": {
                    "kind": "feature",
                    "path": database_source,
                    "selector": "",
                },
            }
        )
    detail_specs = (
        ("place_map_metrics", "place_map_summary", getattr(step.feature, "map", None)),
        ("cts_clock_skew_metrics", "cts_clock_skew_table", getattr(step.feature, "step", None)),
        ("route_layer_metrics", "layer_table", getattr(step.feature, "step", None)),
        (
            "rcx_electrical_corner_metrics",
            "rcx_spef_corner_table",
            getattr(step.feature, "step", None),
        ),
        ("sta_path_group_metrics", "path_group_table", step.feature.dir),
    )
    for detail_id, presentation, feature_path in detail_specs:
        summary = step_metrics.data.get(detail_id)
        if not isinstance(summary, dict):
            continue
        if detail_id == "sta_path_group_metrics":
            source_files = summary.get("source_files")
            if not isinstance(source_files, list) or not source_files:
                continue
            feature_path = source_files[0]
        source_path = _relative_step_path(step, feature_path)
        if source_path is None:
            continue
        details.append(
            {
                "id": detail_id,
                "presentation": presentation,
                "summary": _normalise_feature_paths(step, summary),
                "feature_source": {
                    "kind": "feature",
                    "path": source_path,
                    "selector": (
                        "/cts/timing_quality"
                        if detail_id == "cts_clock_skew_metrics"
                        else "/rcx/signoff_metrics"
                        if detail_id == "rcx_electrical_corner_metrics"
                        else ""
                    ),
                },
            }
        )
    if step.name == StepEnum.DRC.value:
        feature_path = getattr(step.feature, "step", None)
        source_path = _relative_step_path(step, feature_path)
        if source_path is not None:
            rule_layers = [
                {
                    "metric_id": record["metric_id"],
                    "display_name": record["display_name"],
                    "value": record["value"],
                    "unit": record["unit"],
                }
                for record in _drc_rule_layer_hotspot_records(step)
            ]
            details.append(
                {
                    "id": "drc_rule_layer_summary",
                    "presentation": "rule_layer_table",
                    "summary": {"top_violations": rule_layers},
                    "feature_source": {
                        "kind": "feature",
                        "path": source_path,
                        "selector": "/drc/distribution",
                    },
                }
            )
    if step.name == StepEnum.LVS.value:
        feature_path = getattr(step.feature, "step", None)
        source_path = _relative_step_path(step, feature_path)
        summary = lvs_detail_summary(local_feature(step, feature_path))
        if source_path is not None and summary is not None:
            details.append(
                {
                    "id": "lvs_connectivity_summary",
                    "presentation": "lvs_connectivity_tables",
                    "summary": summary,
                    "feature_source": {
                        "kind": "feature",
                        "path": source_path,
                        "selector": "/lvs"
                        if isinstance((feature_data(step, feature_path) or {}).get("lvs"), dict)
                        else "",
                    },
                }
            )
    return details


def build_qor_metrics_payload(
    workspace: Workspace, step: WorkspaceStep, step_metrics: StepMetrics
) -> dict:
    records = []
    invalid_metric_source_ids = []
    evidence = (
        feature_data(step, step.feature.step)
        if step.name in {"lvs", "routing"} and step.feature.step
        else {}
    )
    evidence = evidence if isinstance(evidence, dict) else {}
    route = evidence.get("routing")
    route = route if isinstance(route, dict) else {}
    routing = route_values(route)
    for legacy_name, raw_value in step_metrics.data.items():
        mapping = QOR_METRIC_MAP.get(legacy_name)
        if mapping is None:
            continue
        power_analysis_name = _POWER_ANALYSIS_METRIC_NAMES.get(legacy_name)
        if step.name == StepEnum.POWER_ANALYSIS.value and power_analysis_name is not None:
            mapping = {
                **mapping,
                "name": power_analysis_name,
                "display_name": mapping["display_name"].replace("Synthesis", "Power Analysis"),
            }

        value = _qor_number(raw_value)
        if value is None:
            continue

        metric_id = mapping["name"]
        corner = _sta_qor_record_corner(step_metrics, legacy_name)
        scope, project_role, step_role = _metric_scope_and_roles(step, metric_id)
        analysis_group, rating = _metric_analysis_group_and_rating(
            step, metric_id, project_role, mapping["polarity"]
        )
        if step.name == StepEnum.STA.value and corner is not None:
            scope = "all_configured_corners"
        record = {
            "id": metric_id,
            "display_name": mapping["display_name"],
            "value": value,
            "unit": mapping["unit"],
            "category": mapping["dimension"],
            "direction": mapping["polarity"],
            "scope": scope,
            "corner": corner,
            "project_role": project_role,
            "step_role": step_role,
            "analysis_group": analysis_group,
            "rating": rating,
            "confidence": mapping.get("confidence", "high"),
        }
        corner_context = _sta_corner_context(step, corner)
        if corner_context is not None:
            record["corner_context"] = corner_context
        source = _metric_feature_source(step, metric_id, corner=corner)
        if source and (
            metric_id in DR_FIELDS or metric_id in LA_FIELDS or metric_id == "lvs_count"
        ):
            measured = lvs_count(evidence) if metric_id == "lvs_count" else routing.get(metric_id)
            if measured is None or measured[0] != value:
                invalid_metric_source_ids.append(metric_id)
                continue
            source["selector"] = measured[1]
            if metric_id in DR_FIELDS and "committed_dr_iter" not in route:
                record["confidence"] = "medium"
                source["selection"] = "legacy_max_iteration"
            if measured[1].endswith("/violations"):
                source["aggregation"] = "length"
        if source and metric_id in {"place_hpwl", "place_grwl", "place_flute_wirelength"}:
            map_data = feature_data(step, getattr(step.feature, "map", None) or "")
            wire = map_data.get("Wirelength") if isinstance(map_data, dict) else None
            wire = wire if isinstance(wire, dict) else {}
            scale = wire_scale(wire, _design_dbu(step))
            raw = wire.get(source["selector"].split("/")[-1])
            if (
                scale is None
                or not isinstance(raw, (int, float))
                or isinstance(raw, bool)
                or raw < 0
                or _scaled_qor_number(raw, scale=scale) != value
            ):
                invalid_metric_source_ids.append(metric_id)
                continue
            source["scale_to_um"] = scale
            if wire.get("unit") != "um" and "dbu_per_micron" not in wire:
                source["dbu_source"] = {
                    "path": _relative_step_path(step, getattr(step.feature, "db", None)),
                    "selector": "/Design Layout/design_dbu",
                }
        if not _is_feature_source(source):
            invalid_metric_source_ids.append(metric_id)
            continue
        record["source"] = source
        records.append(record)

    if step.name == StepEnum.STA.value:
        feature_path = getattr(step.feature, "step", None)
        source_path = _relative_step_path(step, feature_path)
        if feature_path is not None and source_path is not None:
            target_record = target_frequency_record(json_read(feature_path), source_path)
            if target_record is not None:
                records.append(target_record)
    records.extend(phase_records(step))
    details = []
    invalid_detail_ids = []
    for detail in [*_qor_detail_records(step, step_metrics), *phase_details(step)]:
        if _is_feature_source(detail.get("feature_source")):
            details.append(detail)
        else:
            invalid_detail_ids.append(detail["id"])
    payload: dict = {
        "schema_version": 3,
        "analysis_revision": QOR_ANALYSIS_REVISION,
        "tool": step.tool,
        "step": step.name,
        "design": workspace.design.name,
        "status": "success",
        "metrics": records,
        "details": details,
        "integrity": {
            "status": (
                "pass" if not invalid_metric_source_ids and not invalid_detail_ids else "incomplete"
            ),
            "invalid_metric_source_ids": sorted(set(invalid_metric_source_ids)),
            "invalid_detail_ids": sorted(set(invalid_detail_ids)),
        },
    }
    if step.name == StepEnum.ANTENNA_CHECK.value and unverified_antenna_zero(
        read_antenna_check(step.feature.step)
    ):
        payload["integrity"]["unverified_metric_ids"] = ["antenna_violation_count"]
    add_run_facts(step, payload)
    return payload


def add_run_facts(step: WorkspaceStep, payload: dict) -> None:
    """Complete the tool measurements with run facts and index their feature sources."""
    records = payload["metrics"]
    for record in _run_feature_qor_records(step):
        if _is_feature_source(record.get("source")):
            records.append(record)
        else:
            payload["integrity"]["invalid_metric_source_ids"].append(record["id"])
            payload["integrity"]["status"] = "incomplete"
    records.sort(key=lambda record: record["id"])
    timing_constraints = _timing_constraint_context(step)
    sources = []
    seen_sources = set()
    source_records = [*records, *payload["details"]]
    if timing_constraints is not None and _is_feature_source(timing_constraints["source"]):
        payload["context"] = {"timing_constraints": timing_constraints}
        source_records.append({"source": timing_constraints["source"]})
    for record in source_records:
        source = record.get("source", record.get("feature_source"))
        if not isinstance(source, dict):
            continue
        key = (source.get("kind"), source.get("path"))
        if not isinstance(key[1], str) or not key[1] or key in seen_sources:
            continue
        seen_sources.add(key)
        sources.append({"kind": key[0], "path": key[1]})

    payload["sources"] = sources
