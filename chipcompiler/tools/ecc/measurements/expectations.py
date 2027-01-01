from chipcompiler.data.types import StepEnum, ToolName
from chipcompiler.tools.ecc.qor_gates import (
    STA_DRV_METRIC_IDS,
)

_POWER_ANALYSIS_METRIC_NAMES = {
    "Power internal [uW]": "power_analysis_internal_uw",
    "Power switching [uW]": "power_analysis_switching_uw",
    "Power dynamic [uW]": "power_analysis_dynamic_uw",
    "Power leakage [uW]": "power_analysis_leakage_uw",
}

QOR_ANALYSIS_REVISION = "quality-gates-v4-feature-2"

QOR_HOTSPOT_METRIC_HINTS = {
    "place_congestion_egr_overflow_total": {
        "kind": "congestion",
        "severity": "warning",
        "description": "Placement EGR overflow is present.",
    },
    "place_congestion_egr_overflow_max": {
        "kind": "congestion",
        "severity": "warning",
        "description": "Placement EGR overflow peak is present.",
    },
    "place_rudy_utilization_max": {
        "kind": "congestion",
        "severity": "warning",
        "description": "Placement RUDY utilization peak is present.",
    },
    "place_lutrudy_utilization_max": {
        "kind": "congestion",
        "severity": "warning",
        "description": "Placement LUT-RUDY utilization peak is present.",
    },
    "route_la_total_overflow": {
        "kind": "routing_overflow",
        "severity": "critical",
        "description": "Route layer assignment overflow is present.",
    },
    "route_dr_total_violation_count": {
        "kind": "routing_violation",
        "severity": "critical",
        "description": "Route detailed routing violations are present.",
    },
}

QOR_EXPECTED_METRICS_BY_STEP = {
    StepEnum.SYNTHESIS.value: [
        "synthesis_cell_area",
        "synthesis_cell_count",
        "synthesis_wire_count",
        "synthesis_port_count",
    ],
    StepEnum.POST_FLOORPLAN.value: [
        "die_area",
        "die_width",
        "die_height",
        "die_utilization",
        "core_utilization",
        "io_pin_count",
        "instance_count",
        "net_count",
    ],
    StepEnum.PLACEMENT.value: [
        "place_hpwl",
        "place_grwl",
        "place_flute_wirelength",
        "place_congestion_egr_overflow_total",
        "place_congestion_egr_overflow_max",
        "place_rudy_utilization_max",
        "place_lutrudy_utilization_max",
    ],
    StepEnum.CTS.value: [
        "cts_buffer_count",
        "cts_buffer_area",
        "clock_path_max_buffer",
        "clock_path_min_buffer",
        "clock_wirelength",
        "cts_clock_wirelength_max",
        "cts_clock_tree_max_level",
        "cts_worst_optimized_skew_ns",
        "cts_worst_max_insertion_latency_ns",
        "cts_skew_target_unmet_count",
    ],
    StepEnum.ROUTING.value: [
        "route_wirelength",
        "route_via_count",
        "route_dr_total_violation_count",
        "route_dr_total_patch_count",
        "route_dr_total_wirelength",
        "route_dr_total_via_count",
        "route_la_total_overflow",
        "route_la_total_demand",
    ],
    StepEnum.DRC.value: [
        "drc_count",
    ],
    StepEnum.LVS.value: [
        "lvs_count",
    ],
    StepEnum.ANTENNA_CHECK.value: [
        "antenna_violation_count",
        "antenna_signal_net_count",
        "antenna_gate_pin_count",
    ],
    StepEnum.RCX.value: [
        "rcx_spef_file_count",
        "rcx_expected_corner_count",
        "rcx_missing_corner_count",
        "rcx_spef_parse_failure_count",
        "rcx_worst_total_capacitance_ff",
        "rcx_worst_coupling_capacitance_ff",
        "rcx_worst_total_resistance_ohm",
        "rcx_output_def_exists",
        "rcx_output_gds_exists",
    ],
    StepEnum.STA.value: [
        "sta_setup_wns",
        "sta_setup_tns",
        "sta_hold_wns",
        "sta_hold_tns",
        "sta_corner_count",
        "sta_expected_corner_count",
        "sta_missing_corner_count",
        "sta_setup_violation_count",
        "sta_hold_violation_count",
        *STA_DRV_METRIC_IDS,
    ],
    StepEnum.POWER_ANALYSIS.value: [
        "power_analysis_internal_uw",
        "power_analysis_switching_uw",
        "power_analysis_dynamic_uw",
        "power_analysis_leakage_uw",
    ],
    StepEnum.HARDEN.value: [
        "harden_gds_exists",
        "harden_lef_exists",
        "harden_lib_exists",
        "harden_artifact_missing_count",
    ],
}

QOR_EXPECTED_METRICS_BY_TOOL_AND_STEP: dict[str, dict[str, list[str]]] = {
    ToolName.PLACEOPT.value: {
        StepEnum.CTS.value: [
            "clock_count",
            "clock_area",
            "std_cell_count",
            "std_cell_area",
            "instance_count",
            "net_count",
        ],
        StepEnum.ROUTING.value: [
            "route_wirelength",
            "route_via_count",
            "route_dr_total_violation_count",
            "route_dr_total_patch_count",
            "route_dr_total_wirelength",
            "route_dr_total_via_count",
            "route_la_total_overflow",
        ],
    },
}


def expected_qor_metrics_for_step(step_name: str, tool: str | None = None) -> list[str]:
    """Return required QoR metric IDs for *step_name*, respecting tool-specific contracts."""
    if tool is not None:
        tool_overrides = QOR_EXPECTED_METRICS_BY_TOOL_AND_STEP.get(tool)
        if tool_overrides is not None and step_name in tool_overrides:
            return list(tool_overrides[step_name])
    return list(QOR_EXPECTED_METRICS_BY_STEP.get(step_name, []))
