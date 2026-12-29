from chipcompiler.analysis.qor.evidence import feature_data, local_feature
from chipcompiler.analysis.qor.physical import lvs_count, route_values, wire_scale
from chipcompiler.analysis.qor.power import read_power_step_summary_json
from chipcompiler.data.artifacts.lef import delivery_kind
from chipcompiler.data.artifacts.power import power_step_path
from chipcompiler.data.artifacts.spef import (
    _SPEF_RESISTANCE_UNIT_TO_OHM as _SPEF_RESISTANCE_UNIT_TO_OHM,
)
from chipcompiler.data.artifacts.spef import (
    SPEF_CAPACITANCE_UNIT_TO_FF as SPEF_CAPACITANCE_UNIT_TO_FF,
)
from chipcompiler.data.artifacts.spef import spef_entry_value as spef_entry_value
from chipcompiler.data.artifacts.spef import spef_unit_scale as spef_unit_scale
from chipcompiler.data.step import StepMetrics
from chipcompiler.data.types import SkippableStepEnum, StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.execution.antenna import antenna_check_metrics
from chipcompiler.tools.ecc.measurements.artifacts import (
    _artifact_exists,
    save_cts_timing_feature_facts,
    save_rcx_spef_feature_facts,
    save_step_feature_facts,
)
from chipcompiler.tools.ecc.measurements.catalog import QOR_METRIC_MAP
from chipcompiler.tools.ecc.measurements.corners import (
    STA_TIMING_NEAR_FAIL_SLACK_NS,
)
from chipcompiler.tools.ecc.measurements.expectations import (
    QOR_ANALYSIS_REVISION,
    QOR_EXPECTED_METRICS_BY_STEP,
    QOR_HOTSPOT_METRIC_HINTS,
)
from chipcompiler.tools.ecc.measurements.hotspots import build_qor_hotspots_payload
from chipcompiler.tools.ecc.measurements.physical import (
    _add_number_metric,
    _design_dbu,
    _place_map_metrics,
    _route_layer_metrics,
    build_metrics_db,
)
from chipcompiler.tools.ecc.measurements.publication import (
    save_qor_hotspots,
    save_qor_metrics,
    save_qor_summary,
)
from chipcompiler.tools.ecc.measurements.records import build_qor_metrics_payload
from chipcompiler.tools.ecc.measurements.roles import STA_QOR_CORNER_FIELDS
from chipcompiler.tools.ecc.measurements.roles import (
    _metric_scope_and_roles as _metric_scope_and_roles,
)
from chipcompiler.tools.ecc.measurements.sta import sta_measurements
from chipcompiler.tools.ecc.measurements.summary import (
    _harden_signoff_source,
    _harden_source_passed,
    _harden_source_reason,
    build_qor_summary_payload,
)
from chipcompiler.tools.ecc.measurements.timing import (
    STA_TIMING_DOMINANT_STAGES_MAX_COUNT,
    STA_TIMING_ISSUES_MAX_COUNT,
    _save_sta_timing_issues,
)
from chipcompiler.tools.ecc.measurements.warnings import power_warnings
from chipcompiler.tools.ecc.phase_metrics import readable_views
from chipcompiler.tools.ecc.qor_gates import (
    build_step_quality_gates as _quality_gates,
)
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.utility import dict_to_str

__all__ = [
    "QOR_METRIC_MAP",
    "QOR_ANALYSIS_REVISION",
    "QOR_HOTSPOT_METRIC_HINTS",
    "QOR_EXPECTED_METRICS_BY_STEP",
    "build_metrics_db",
    "STA_TIMING_ISSUES_MAX_COUNT",
    "STA_TIMING_DOMINANT_STAGES_MAX_COUNT",
    "save_rcx_spef_feature_facts",
    "save_cts_timing_feature_facts",
    "save_step_feature_facts",
    "STA_QOR_CORNER_FIELDS",
    "STA_TIMING_NEAR_FAIL_SLACK_NS",
    "build_qor_metrics_payload",
    "build_qor_summary_payload",
    "build_qor_hotspots_payload",
    "save_qor_metrics",
    "save_qor_summary",
    "save_qor_hotspots",
    "save_step_metrics",
    "build_step_metrics",
    "build_metrics_emir",
    "build_metrics_power",
    "build_metrics_floorplan",
    "build_metrics_filler",
    "build_metrics_drc",
    "build_metrics_lvs",
    "build_metrics_antenna",
    "build_metrics_routing",
    "build_metrics_rcx",
    "build_metrics_sta",
    "build_metrics_harden",
    "build_metrics_legalization",
    "build_metrics_cts",
    "build_metrics_placement",
    "_quality_gates",
    "_save_sta_timing_issues",
    "_harden_signoff_source",
    "_harden_source_passed",
    "_harden_source_reason",
]


def save_step_metrics(workspace: Workspace, step: WorkspaceStep, step_metrics: StepMetrics) -> bool:
    qor_metrics = build_qor_metrics_payload(
        workspace=workspace,
        step=step,
        step_metrics=step_metrics,
    )
    if not save_qor_metrics(
        workspace=workspace,
        step=step,
        step_metrics=step_metrics,
        qor_metrics=qor_metrics,
    ):
        return False
    if not save_qor_summary(
        workspace=workspace,
        step=step,
        step_metrics=step_metrics,
        qor_metrics=qor_metrics,
    ):
        return False
    return save_qor_hotspots(
        workspace=workspace,
        step=step,
        step_metrics=step_metrics,
        qor_metrics=qor_metrics,
    )


def build_step_metrics(
    workspace: Workspace, step: EccStep, subflow: EccSubFlow | None = None
) -> StepMetrics | None:
    """
    Build and return a StepMetrics instance for the given workspace step.
    """
    # update sub flow metrics state
    sub_flow = (
        subflow if subflow is not None else EccSubFlow(workspace=workspace, workspace_step=step)
    )

    # step matrics
    metrics = None
    match step.name:
        case (
            StepEnum.PRE_FLOORPLAN.value
            | StepEnum.MACRO_PLACEMENT.value
            | StepEnum.POST_FLOORPLAN.value
        ):
            metrics = build_metrics_floorplan(workspace, step)
        case StepEnum.PLACEMENT.value:
            metrics = build_metrics_placement(workspace, step)
        case StepEnum.CTS.value:
            metrics = build_metrics_cts(workspace, step)
        case StepEnum.DIFF_SIZING.value | SkippableStepEnum.DIFF_OPT.value:
            metrics = build_metrics_legalization(workspace, step)
        case StepEnum.POWER_ANALYSIS.value:
            metrics = build_metrics_power(workspace, step)
        case StepEnum.EMIR.value:
            metrics = build_metrics_emir(workspace, step)
        case (
            StepEnum.PREPLACE.value
            | SkippableStepEnum.TIMING_OPT.value
            | StepEnum.LEGALIZATION.value
        ):
            metrics = build_metrics_legalization(workspace, step)
        case StepEnum.ROUTING.value:
            metrics = build_metrics_routing(workspace, step)
        case StepEnum.DRC.value:
            metrics = build_metrics_drc(workspace, step)
        case StepEnum.LVS.value:
            metrics = build_metrics_lvs(workspace, step)
        case StepEnum.ANTENNA_CHECK.value:
            metrics = build_metrics_antenna(workspace, step)
        case StepEnum.FILLER.value:
            metrics = build_metrics_filler(workspace, step)
        case StepEnum.RCX.value:
            metrics = build_metrics_rcx(workspace, step)
        case StepEnum.STA.value:
            metrics = build_metrics_sta(workspace, step)
        case StepEnum.HARDEN.value:
            metrics = build_metrics_harden(workspace, step)

    if metrics is None:
        workspace.logger.info("\nno metrics - %s\n", step.name)
        return metrics

    info = {}
    data = feature_data(step, getattr(step.feature, "db", "") or "")
    if data:
        instance_num = data.get("Design Statis", {}).get("num_instances")
        if instance_num is not None:
            info["instance"] = instance_num

        if metrics.data.get("Frequency [MHz]", 0) > 0:
            info["frequency"] = metrics.data.get("Frequency [MHz]", 0)

    sub_flow.update_step(
        step_name=EccSubFlowEnum.analysis.value,
        state=StateEnum.Success,
        info=info,
    )

    workspace.logger.info("\nmetrics - \n%s", dict_to_str(metrics.data))
    return metrics


def build_metrics_emir(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    data = feature_data(step, step.feature.step or "")
    fields = data.get("emir") if isinstance(data, dict) else None
    if not isinstance(fields, dict):
        return None
    metrics = {
        key: fields[key]
        for key in (
            "emir_ir_drop_ratio",
            "emir_vdd_worst_drop_ratio",
            "emir_vss_worst_bounce_ratio",
            "emir_em_violation_count",
        )
        if key in fields
    }
    return _finish_step_metrics(workspace, step, StepMetrics(), metrics)


def build_metrics_power(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    if not step.feature.dir:
        return None
    path = power_step_path(step.feature.dir)
    path = local_feature(step, path)
    if path is None:
        return None
    summary = read_power_step_summary_json(path)
    if summary is None:
        return None
    warnings = power_warnings(step)
    if warnings["count"] and not save_step_feature_facts(step, "modeling_warnings", warnings):
        return None
    metrics = {
        "Power internal [uW]": summary.internal_uw,
        "Power switching [uW]": summary.switching_uw,
        "Power dynamic [uW]": summary.dynamic_uw,
        "Power leakage [uW]": summary.leakage_uw,
    }
    return _finish_step_metrics(workspace, step, StepMetrics(), metrics)


def _finish_step_metrics(
    workspace: Workspace,
    step: EccStep,
    step_metrics: StepMetrics,
    metrics: dict,
) -> StepMetrics | None:
    """Attach the collected metrics, then persist them.

    Returns None when the metrics could not be saved.
    """
    step_metrics.data = metrics

    if save_step_metrics(workspace, step, step_metrics):
        return step_metrics
    return None


def build_metrics_floorplan(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build and return floorplan metrics dictionary.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}

    # db summary matrics
    metrics.update(build_metrics_db(workspace, step))

    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_filler(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build and return filler metrics dictionary.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}

    # db summary matrics
    metrics.update(build_metrics_db(workspace, step))

    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_drc(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build and return DRC metrics dictionary.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}

    # db summary matrics
    metrics.update(build_metrics_db(workspace, step))

    # step matrics
    json_path = getattr(step.feature, "step", "") or ""
    data = feature_data(step, json_path)
    if isinstance(data, dict):
        drc = data.get("drc", {})
        if isinstance(drc, dict):
            _add_number_metric(metrics, "drc_num", drc.get("number"))

    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_lvs(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build and return LVS metrics dictionary.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}

    # db summary matrics
    metrics.update(build_metrics_db(workspace, step))

    # step matrics
    json_path = getattr(step.feature, "step", "") or ""
    data = feature_data(step, json_path)
    if isinstance(data, dict):
        result = lvs_count(data)
        if result is not None:
            metrics["lvs_count"] = result[0]

    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_antenna(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """Build antenna metrics from the iMJ step JSON (violations plus coverage counters)."""
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""
    metrics = antenna_check_metrics(getattr(step.feature, "step", "") or "")
    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_routing(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build and return routing metrics dictionary.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}

    # db summary matrics
    metrics.update(build_metrics_db(workspace, step))

    # step matrics
    json_path = getattr(step.feature, "db", "") or ""
    data = feature_data(step, json_path)
    if isinstance(data, dict):
        nets = data.get("Nets", {})
        if isinstance(nets, dict):
            _add_number_metric(metrics, "wire_len", nets.get("wire_len"))
            _add_number_metric(metrics, "num_via", nets.get("num_via"))

    route_data = feature_data(step, getattr(step.feature, "step", "") or "")
    if isinstance(route_data, dict):
        route = route_data.get(StepEnum.ROUTING.value, {})
        route = route if isinstance(route, dict) else {}
        metrics["route_layer_metrics"] = _route_layer_metrics(
            route,
            getattr(step.feature, "step", "") or "",
        )
        metrics.update({key: value for key, (value, _) in route_values(route).items()})

    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_rcx(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build RCX metrics from its bounded feature facts.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}
    metrics.update(build_metrics_db(workspace, step))
    feature = feature_data(step, getattr(step.feature, "step", "") or "")
    rcx = feature.get("rcx") if isinstance(feature, dict) else None
    rcx = rcx if isinstance(rcx, dict) else {}
    signoff_metrics = rcx.get("signoff_metrics")
    signoff_metrics = signoff_metrics if isinstance(signoff_metrics, dict) else {}
    for metric_id, feature_key in (
        ("rcx_spef_file_count", "spef_file_count"),
        ("rcx_expected_corner_count", "expected_corner_count"),
        ("rcx_missing_corner_count", "missing_corner_count"),
        ("rcx_output_def_exists", "output_def_exists"),
        ("rcx_output_gds_exists", "output_gds_exists"),
    ):
        _add_number_metric(metrics, metric_id, rcx.get(feature_key))

    electrical_summary = rcx.get("electrical_summary")
    electrical_summary = electrical_summary if isinstance(electrical_summary, dict) else {}
    for metric_id, feature_key in (
        ("rcx_spef_parse_failure_count", "parse_failure_count"),
        ("rcx_worst_total_capacitance_ff", "worst_total_capacitance_ff"),
        ("rcx_worst_coupling_capacitance_ff", "worst_coupling_capacitance_ff"),
        ("rcx_worst_total_resistance_ohm", "worst_total_resistance_ohm"),
    ):
        _add_number_metric(metrics, metric_id, electrical_summary.get(feature_key))
    if electrical_summary:
        metrics["rcx_electrical_corner_metrics"] = {
            "schema_version": electrical_summary.get("schema_version"),
            "parsed_corner_count": electrical_summary.get("parsed_corner_count"),
            "parse_failure_count": electrical_summary.get("parse_failure_count"),
            "worst_total_capacitance_ff": electrical_summary.get("worst_total_capacitance_ff"),
            "worst_coupling_capacitance_ff": electrical_summary.get(
                "worst_coupling_capacitance_ff"
            ),
            "worst_total_resistance_ohm": electrical_summary.get("worst_total_resistance_ohm"),
            "coverage": signoff_metrics.get("coverage"),
            "rc_corners": signoff_metrics.get("rc_corners", []),
        }

    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_sta(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    metrics = sta_measurements(workspace, step)
    if metrics is None:
        return None
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""
    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_harden(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build final harden package completeness metrics.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}
    metrics.update(build_metrics_db(workspace, step))

    output_dir = step.output.dir or ""
    # Final delivery requires the implementation artifacts.  The LIB source
    # audit TSV is no longer emitted by STA, and preview rendering is a UI aid
    # generated after analysis, so neither belongs to package completeness.
    artifact_checks = {
        "harden_gds_exists": _artifact_exists(
            getattr(step.output, "gds", "") or "", output_dir, "*.gds"
        ),
        "harden_lef_exists": _artifact_exists(
            getattr(step.output, "lef", "") or "", output_dir, "*.lef"
        ),
        "harden_lib_exists": _artifact_exists(
            getattr(step.output, "lib", "") or "", output_dir, "*.lib"
        ),
    }
    metrics.update(artifact_checks)
    metrics["harden_artifact_missing_count"] = sum(
        1 for exists in artifact_checks.values() if exists == 0
    )
    if not save_step_feature_facts(
        step,
        "harden",
        {
            "delivery_kind": delivery_kind(workspace.config.get("floorplan")),
            "artifacts": artifact_checks,
            "readable": readable_views(step),
            "artifact_missing_count": metrics["harden_artifact_missing_count"],
        },
    ):
        return None

    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_legalization(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build and return legalization metrics dictionary.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}

    # db summary matrics
    metrics.update(build_metrics_db(workspace, step))

    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_cts(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build and return CTS metrics dictionary.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}

    # db summary matrics
    metrics.update(build_metrics_db(workspace, step))

    # step matrics
    json_path = getattr(step.feature, "step", "") or ""
    data = feature_data(step, json_path)
    if isinstance(data, dict):
        cts = data.get(StepEnum.CTS.value, {})
        cts = cts if isinstance(cts, dict) else {}
        for metric in (
            "buffer_num",
            "buffer_area",
            "clock_path_max_buffer",
            "clock_path_min_buffer",
            "max_level_of_clock_tree",
        ):
            _add_number_metric(metrics, metric, cts.get(metric))
        # iCTS writes the clock wirelengths in database units; the metrics are in um.
        dbu = _design_dbu(step)
        if dbu is not None:
            for metric in ("total_clock_wirelength", "max_clock_wirelength"):
                _add_number_metric(metrics, metric, cts.get(metric), scale=1 / dbu)
        timing_quality = cts.get("timing_quality")
        timing_quality = timing_quality if isinstance(timing_quality, dict) else {}
        if timing_quality.get("availability") == "available":
            _add_number_metric(
                metrics,
                "cts_worst_optimized_skew_ns",
                timing_quality.get("worst_optimized_skew_ns"),
            )
            _add_number_metric(
                metrics,
                "cts_worst_max_insertion_latency_ns",
                timing_quality.get("worst_max_insertion_latency_ns"),
            )
            _add_number_metric(
                metrics,
                "cts_skew_target_unmet_count",
                timing_quality.get("target_unmet_count"),
            )
            metrics["cts_clock_skew_metrics"] = {
                "schema_version": timing_quality.get("schema_version"),
                "clock_count": timing_quality.get("clock_count"),
                "target_unmet_count": timing_quality.get("target_unmet_count"),
                "worst_optimized_skew_ns": timing_quality.get("worst_optimized_skew_ns"),
                "worst_max_insertion_latency_ns": timing_quality.get(
                    "worst_max_insertion_latency_ns"
                ),
            }

    return _finish_step_metrics(workspace, step, step_metrics, metrics)


def build_metrics_placement(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """
    Build and return placement metrics dictionary.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}

    # db summary matrics
    metrics.update(build_metrics_db(workspace, step))

    # Placement congestion and wirelength are emitted through placement.map.json.
    # The old placement.step.json overflow/bin fields are not part of the current
    # DreamPlace feature contract.
    map_data = feature_data(step, getattr(step.feature, "map", None) or "")
    if isinstance(map_data, dict):
        metrics["place_map_metrics"] = _place_map_metrics(
            map_data,
            getattr(step.feature, "map", None) or "",
        )
        wirelength = map_data.get("Wirelength", {})
        wirelength = wirelength if isinstance(wirelength, dict) else {}
        scale = wire_scale(wirelength, _design_dbu(step))
        if scale is not None:
            for field in ("HPWL", "GRWL", "FLUTE"):
                _add_number_metric(metrics, field, wirelength.get(field), scale=scale)

        congestion = map_data.get("Congestion", {})
        congestion = congestion if isinstance(congestion, dict) else {}
        overflow = congestion.get("overflow", {})
        utilization = congestion.get("utilization", {})
        overflow = overflow if isinstance(overflow, dict) else {}
        utilization = utilization if isinstance(utilization, dict) else {}
        _add_number_metric(
            metrics,
            "place_congestion_egr_overflow_total",
            overflow.get("total", {}).get("union"),
        )
        _add_number_metric(
            metrics,
            "place_congestion_egr_overflow_max",
            overflow.get("max", {}).get("union"),
        )
        _add_number_metric(
            metrics,
            "place_rudy_utilization_max",
            utilization.get("rudy", {}).get("max", {}).get("union"),
        )
        _add_number_metric(
            metrics,
            "place_lutrudy_utilization_max",
            utilization.get("lutrudy", {}).get("max", {}).get("union"),
        )

    return _finish_step_metrics(workspace, step, step_metrics, metrics)
