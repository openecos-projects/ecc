from pathlib import Path

from chipcompiler.analysis.qor.evidence import feature_data
from chipcompiler.data.artifacts.names import (
    POST_SYNTHESIS_STA_CORNER,
    STA_POWER_SUMMARY_FILENAME,
    STA_QOR_SUMMARY_FILENAME,
)
from chipcompiler.data.artifacts.power import power_step_path
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import WorkspaceStep
from chipcompiler.tools.ecc.measurements.roles import _relative_step_path
from chipcompiler.tools.ecc.qor_gates import (
    qor_number as _qor_number,
)

_DB_FEATURE_SELECTORS = {
    "die_area": "/Design Layout/die_area",
    "core_area": "/Design Layout/core_area",
    "die_width": "/Design Layout/die_bounding_width",
    "die_height": "/Design Layout/die_bounding_height",
    "die_utilization": "/Design Layout/die_usage",
    "core_utilization": "/Design Layout/core_usage",
    "die_physical_occupancy": "/Design Layout/die_physical_occupancy",
    "core_physical_occupancy": "/Design Layout/core_physical_occupancy",
    "effective_std_cell_utilization": "/Design Layout/std_cell_utilization",
    "io_pin_count": "/Design Statis/num_iopins",
    "instance_count": "/Design Statis/num_instances",
    "instance_area": "/Instances/total/area",
    "net_count": "/Design Statis/num_nets",
    "macro_count": "/Instances/macros/num",
    "macro_area": "/Instances/macros/area",
    "std_cell_count": "/Instances/logic/num",
    "std_cell_area": "/Instances/logic/area",
    "clock_count": "/Instances/clock/num",
    "clock_area": "/Instances/clock/area",
    "io_pad_count": "/Instances/iopads/num",
    "io_pad_area": "/Instances/iopads/area",
}


_STA_FEATURE_SELECTORS = {
    "sta_setup_wns": "/summary/setup/wns",
    "sta_setup_tns": "/summary/setup/tns",
    "sta_hold_wns": "/summary/hold/wns",
    "sta_hold_tns": "/summary/hold/tns",
    "sta_frequency_mhz": "/summary/setup/frequency_mhz",
    "sta_reg2reg_frequency_mhz": "/summary/setup/reg2reg_frequency_mhz",
}

_STA_AGGREGATE_FEATURE_SELECTORS = {
    "sta_corner_count": "/sta/signoff_metrics/coverage/available_count",
    "sta_expected_corner_count": "/sta/signoff_metrics/coverage/expected_count",
    "sta_missing_corner_count": "/sta/signoff_metrics/coverage/missing_count",
    "sta_setup_violation_count": "/sta/signoff_metrics/setup/violation_count",
    "sta_hold_violation_count": "/sta/signoff_metrics/hold/violation_count",
    "sta_max_transition_violation_count": "/sta/signoff_metrics/drv/max_transition_violation_count",
    "sta_max_capacitance_violation_count": (
        "/sta/signoff_metrics/drv/max_capacitance_violation_count"
    ),
    "sta_max_fanout_violation_count": "/sta/signoff_metrics/drv/max_fanout_violation_count",
}

_RUN_FEATURE_METRICS = (
    ("runtime_seconds", "Step Runtime", "s", "/run/runtime_seconds"),
    ("peak_memory_mb", "Peak Memory", "MB", "/run/peak_memory_mb"),
)


def _run_feature_qor_records(step: WorkspaceStep) -> list[dict]:
    feature_path = getattr(step.feature, "step", None)
    source_path = _relative_step_path(step, feature_path)
    if source_path is None:
        return []

    if feature_path is None:
        return []
    feature = feature_data(step, feature_path)
    run = feature.get("run") if isinstance(feature, dict) else None
    if not isinstance(run, dict):
        return []

    records = []
    for metric_id, display_name, unit, selector in _RUN_FEATURE_METRICS:
        value = _qor_number(run.get(metric_id))
        if value is None or value < 0:
            continue
        records.append(
            {
                "id": metric_id,
                "display_name": display_name,
                "value": value,
                "unit": unit,
                "category": "runtime",
                "direction": "lower_is_better",
                "scope": f"{step.name.lower()}_execution",
                "corner": None,
                "project_role": "trend",
                "step_role": "secondary",
                "analysis_group": "runtime",
                "rating": {"gate": False, "score": False, "trend": True},
                "confidence": "high",
                "source": {
                    "kind": "feature",
                    "path": source_path,
                    "selector": selector,
                },
            }
        )
    return records


def _timing_constraint_context(step: WorkspaceStep) -> dict | None:
    feature_path = getattr(step.feature, "step", None)
    source_path = _relative_step_path(step, feature_path)
    if source_path is None:
        return None

    if feature_path is None:
        return None
    feature = feature_data(step, feature_path)
    constraints = feature.get("constraints") if isinstance(feature, dict) else None
    sdc = constraints.get("sdc") if isinstance(constraints, dict) else None
    if not isinstance(sdc, dict) or sdc.get("availability") != "available":
        return None

    digest = sdc.get("sha256")
    size_bytes = _qor_number(sdc.get("size_bytes"))
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or size_bytes is None
        or size_bytes < 0
        or size_bytes != int(size_bytes)
    ):
        return None
    try:
        int(digest, 16)
    except ValueError:
        return None

    return {
        "sdc_sha256": digest.lower(),
        "sdc_size_bytes": int(size_bytes),
        "source": {
            "kind": "feature",
            "path": source_path,
            "selector": "/constraints/sdc",
        },
    }


def _metric_feature_source(
    step: WorkspaceStep, metric_id: str, corner: str | None = None
) -> dict | None:
    feature_path = None
    selector = ""

    if metric_id.startswith("emir_"):
        feature_path = getattr(step.feature, "step", None)
        selector = f"/emir/{metric_id}"
    elif metric_id.startswith("power_analysis_"):
        feature_dir = getattr(step.feature, "dir", None)
        feature_path = power_step_path(feature_dir) if feature_dir else None
        selector = {
            "power_analysis_internal_uw": "/power_summary/internal_uw",
            "power_analysis_switching_uw": "/power_summary/switching_uw",
            "power_analysis_dynamic_uw": "/power_summary/dynamic_uw",
            "power_analysis_leakage_uw": "/power_summary/leakage_uw",
        }.get(metric_id, "")
    elif metric_id.startswith("synthesis_power_"):
        feature_dir = getattr(step.feature, "dir", None)
        selector = {
            "synthesis_power_internal_uw": "/internal_uw",
            "synthesis_power_switching_uw": "/switching_uw",
            "synthesis_power_dynamic_uw": "/dynamic_uw",
            "synthesis_power_leakage_uw": "/leakage_uw",
        }.get(metric_id, "")
        if step.name == StepEnum.POWER_ANALYSIS.value:
            feature_path = power_step_path(feature_dir) if feature_dir else None
            selector = f"/power_summary{selector}"
        else:
            feature_path = (
                Path(feature_dir) / POST_SYNTHESIS_STA_CORNER / STA_POWER_SUMMARY_FILENAME
                if feature_dir
                else None
            )
    elif metric_id.startswith("synthesis_"):
        feature_path = getattr(step.feature, "stat", None)
        selector = {
            "synthesis_cell_area": "/design/area",
            "synthesis_cell_count": "/design/num_cells",
            "synthesis_wire_count": "/design/num_wires",
            "synthesis_port_count": "/design/num_port_bits",
        }.get(metric_id, "")
    elif metric_id in _DB_FEATURE_SELECTORS:
        feature_path = getattr(step.feature, "db", None)
        selector = _DB_FEATURE_SELECTORS[metric_id]
    elif metric_id.startswith("placeopt_"):
        feature_path = getattr(step.feature, "step", None)
        selector = f"/placeopt/{metric_id}"
    elif metric_id.startswith("place_"):
        feature_path = (
            getattr(step.feature, "map", None)
            if metric_id
            in {
                "place_hpwl",
                "place_grwl",
                "place_flute_wirelength",
                "place_congestion_egr_overflow_total",
                "place_congestion_egr_overflow_max",
                "place_rudy_utilization_max",
                "place_lutrudy_utilization_max",
            }
            else getattr(step.feature, "step", None)
        )
        selector = {
            "place_hpwl": "/Wirelength/HPWL",
            "place_grwl": "/Wirelength/GRWL",
            "place_flute_wirelength": "/Wirelength/FLUTE",
            "place_congestion_egr_overflow_total": ("/Congestion/overflow/total/union"),
            "place_congestion_egr_overflow_max": ("/Congestion/overflow/max/union"),
            "place_rudy_utilization_max": ("/Congestion/utilization/rudy/max/union"),
            "place_lutrudy_utilization_max": ("/Congestion/utilization/lutrudy/max/union"),
        }.get(metric_id, "")
    elif metric_id.startswith("cts_") or metric_id in {
        "clock_wirelength",
        "clock_path_max_buffer",
        "clock_path_min_buffer",
    }:
        feature_path = getattr(step.feature, "step", None)
        selector = {
            "clock_path_max_buffer": "/cts/clock_path_max_buffer",
            "clock_path_min_buffer": "/cts/clock_path_min_buffer",
            "cts_buffer_count": "/cts/buffer_num",
            "cts_buffer_area": "/cts/buffer_area",
            "clock_wirelength": "/cts/total_clock_wirelength",
            "cts_clock_wirelength_max": "/cts/max_clock_wirelength",
            "cts_clock_tree_max_level": "/cts/max_level_of_clock_tree",
            "cts_worst_optimized_skew_ns": ("/cts/timing_quality/worst_optimized_skew_ns"),
            "cts_worst_max_insertion_latency_ns": (
                "/cts/timing_quality/worst_max_insertion_latency_ns"
            ),
            "cts_skew_target_unmet_count": ("/cts/timing_quality/target_unmet_count"),
        }.get(metric_id, "")
    elif metric_id in {"route_wirelength", "route_via_count"}:
        feature_path = getattr(step.feature, "db", None)
        selector = {
            "route_wirelength": "/Nets/wire_len",
            "route_via_count": "/Nets/num_via",
        }.get(metric_id, "")
    elif metric_id.startswith("route_") or metric_id == "drc_count":
        feature_path = getattr(step.feature, "step", None)
        selector = {
            "drc_count": "/drc/number",
            "route_dr_total_violation_count": "/routing/DR",
            "route_dr_total_patch_count": "/routing/DR",
            "route_dr_total_wirelength": "/routing/DR",
            "route_dr_total_via_count": "/routing/DR",
            "route_la_total_overflow": "/routing/LA",
            "route_la_total_demand": "/routing/LA",
        }.get(metric_id, "")
    elif metric_id == "lvs_count":
        feature_path = getattr(step.feature, "step", None)
        selector = "/violations"
    elif metric_id.startswith("antenna_"):
        feature_path = getattr(step.feature, "step", None)
        selector = {
            "antenna_violation_count": "/antenna_check/violation_count",
            "antenna_signal_net_count": "/antenna_check/signal_net_count",
            "antenna_gate_pin_count": "/antenna_check/pins_with_gate_area",
        }.get(metric_id, "")
    elif metric_id.startswith("rcx_") or metric_id.startswith("harden_"):
        feature_path = getattr(step.feature, "step", None)
        selector = {
            "rcx_spef_file_count": "/rcx/spef_file_count",
            "rcx_expected_corner_count": "/rcx/expected_corner_count",
            "rcx_missing_corner_count": "/rcx/signoff_metrics/coverage/missing_count",
            "rcx_spef_parse_failure_count": ("/rcx/signoff_metrics/coverage/unparseable_count"),
            "rcx_worst_total_capacitance_ff": (
                "/rcx/signoff_metrics/parasitic_envelope/worst_total_capacitance_ff"
            ),
            "rcx_worst_coupling_capacitance_ff": (
                "/rcx/signoff_metrics/parasitic_envelope/worst_coupling_capacitance_ff"
            ),
            "rcx_worst_total_resistance_ohm": (
                "/rcx/signoff_metrics/parasitic_envelope/worst_total_resistance_ohm"
            ),
            "rcx_output_def_exists": "/rcx/output_def_exists",
            "rcx_output_gds_exists": "/rcx/output_gds_exists",
            "harden_gds_exists": "/harden/artifacts/harden_gds_exists",
            "harden_lef_exists": "/harden/artifacts/harden_lef_exists",
            "harden_lib_exists": "/harden/artifacts/harden_lib_exists",
            "harden_artifact_missing_count": "/harden/artifact_missing_count",
        }.get(metric_id, "")
    elif metric_id == "sta_suggested_frequency_mhz":
        # Derived from the worst setup WNS persisted with the signoff facts;
        # the SDC target it is measured against is reported separately as
        # sta_target_frequency_mhz.
        feature_path = getattr(step.feature, "step", None)
        selector = "/sta/signoff_metrics/setup/worst_wns_ns"
    elif metric_id in _STA_FEATURE_SELECTORS:
        feature_dir = step.feature.dir
        if feature_dir and corner:
            feature_path = Path(feature_dir) / corner / STA_QOR_SUMMARY_FILENAME
        selector = _STA_FEATURE_SELECTORS.get(metric_id, "")
    elif metric_id in _STA_AGGREGATE_FEATURE_SELECTORS:
        feature_path = getattr(step.feature, "step", None)
        selector = _STA_AGGREGATE_FEATURE_SELECTORS[metric_id]

    path = _relative_step_path(step, feature_path)
    if path is None:
        return None
    return {
        "kind": "feature",
        "path": path,
        "selector": selector,
    }
