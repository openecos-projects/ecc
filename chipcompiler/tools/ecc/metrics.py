#!/usr/bin/env python
import re
from collections import defaultdict
from collections.abc import Sequence
from csv import reader as csv_reader
from math import ceil, isfinite
from operator import itemgetter
from pathlib import Path
from typing import Literal

from chipcompiler.analysis.qor.calibration import (
    OVER_PROVISION_FRACTION,
    suggested_frequency_mhz,
)
from chipcompiler.analysis.qor.summary_contract import (
    is_supported_summary,
    summary_gates,
    summary_quality_status,
)
from chipcompiler.data import (
    EccStep,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    StepMetrics,
    Workspace,
    WorkspaceStep,
)
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.tools.ecc.antenna import antenna_check_metrics
from chipcompiler.tools.ecc.feature_evidence import (
    DR_FIELDS,
    LA_FIELDS,
    feature_data,
    local_feature,
    lvs_count,
    measured_la,
    route_values,
    select_dr,
    wire_scale,
)
from chipcompiler.tools.ecc.phase_metrics import phase_details, phase_records, readable_views
from chipcompiler.tools.ecc.qor_detail_facts import database_fact_summary, lvs_detail_summary
from chipcompiler.tools.ecc.qor_gates import (
    STA_DRV_METRIC_IDS,
)
from chipcompiler.tools.ecc.qor_gates import (
    build_step_quality_gates as _quality_gates,
)
from chipcompiler.tools.ecc.qor_gates import (
    is_feature_source as _is_feature_source,
)
from chipcompiler.tools.ecc.qor_gates import (
    qor_number as _qor_number,
)
from chipcompiler.tools.ecc.sta_qor import (
    POST_SYNTHESIS_STA_CORNER,
    STA_POWER_SUMMARY_FILENAME,
    STA_QOR_SUMMARY_FILENAME,
    StaQorSummary,
    read_power_step_summary_json,
    read_sta_qor_summary,
    read_sta_timing_paths,
    sta_qor_summary_paths,
    sta_timing_paths_paths,
    sta_violation_coverage,
    target_frequency_record,
    target_period_ns,
    temperature_token,
)
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.utility import dict_to_str, json_read, json_write

QOR_METRIC_MAP = {
    "emir_ir_drop_ratio": {
        "name": "emir_ir_drop_ratio",
        "display_name": "Worst voltage deviation",
        "unit": "ratio",
        "dimension": "power_integrity",
        "polarity": "lower_is_better",
    },
    "emir_vdd_worst_drop_ratio": {
        "name": "emir_vdd_worst_drop_ratio",
        "display_name": "VDD IR drop",
        "unit": "ratio",
        "dimension": "power_integrity",
        "polarity": "lower_is_better",
    },
    "emir_vss_worst_bounce_ratio": {
        "name": "emir_vss_worst_bounce_ratio",
        "display_name": "VSS ground bounce",
        "unit": "ratio",
        "dimension": "power_integrity",
        "polarity": "lower_is_better",
    },
    "emir_em_violation_count": {
        "name": "emir_em_violation_count",
        "display_name": "Evaluated EM violations",
        "unit": "count",
        "dimension": "power_integrity",
        "polarity": "lower_is_better",
    },
    "Cell area": {
        "name": "synthesis_cell_area",
        "display_name": "Synthesis Cell Area",
        "unit": "um^2",
        "dimension": "area_cost",
        "polarity": "lower_is_better",
    },
    "Cell number": {
        "name": "synthesis_cell_count",
        "display_name": "Synthesis Cell Count",
        "unit": "count",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "Wire number": {
        "name": "synthesis_wire_count",
        "display_name": "Synthesis Wire Count",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "trend_only",
    },
    "Port number": {
        "name": "synthesis_port_count",
        "display_name": "Synthesis Port Count",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "trend_only",
    },
    # iSTA runs without VCD activity here: non-clock inputs use the default
    # transition density and static probability, so all four values are
    # estimates and stay trend-only until activity provenance is supplied.
    "Power internal [uW]": {
        "name": "synthesis_power_internal_uw",
        "display_name": "Synthesis Internal Power",
        "unit": "uW",
        "dimension": "power_integrity",
        "polarity": "trend_only",
        "confidence": "medium",
    },
    "Power switching [uW]": {
        "name": "synthesis_power_switching_uw",
        "display_name": "Synthesis Switching Power",
        "unit": "uW",
        "dimension": "power_integrity",
        "polarity": "trend_only",
        "confidence": "medium",
    },
    "Power dynamic [uW]": {
        "name": "synthesis_power_dynamic_uw",
        "display_name": "Synthesis Dynamic Power",
        "unit": "uW",
        "dimension": "power_integrity",
        "polarity": "trend_only",
        "confidence": "medium",
    },
    "Power leakage [uW]": {
        "name": "synthesis_power_leakage_uw",
        "display_name": "Synthesis Leakage Power",
        "unit": "uW",
        "dimension": "power_integrity",
        "polarity": "trend_only",
        "confidence": "medium",
    },
    "Die area [μm^2]": {
        "name": "die_area",
        "display_name": "Die Area",
        "unit": "um^2",
        "dimension": "area_cost",
        "polarity": "lower_is_better",
    },
    "Core area [μm^2]": {
        "name": "core_area",
        "display_name": "Core Area",
        "unit": "um^2",
        "dimension": "area_cost",
        "polarity": "lower_is_better",
    },
    "Die width [um]": {
        "name": "die_width",
        "display_name": "Die Width",
        "unit": "um",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "Die height [um]": {
        "name": "die_height",
        "display_name": "Die Height",
        "unit": "um",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "Die util": {
        "name": "die_utilization",
        "display_name": "Die Utilization",
        "unit": "ratio",
        "dimension": "area_cost",
        "polarity": "target_range",
    },
    "Core util": {
        "name": "core_utilization",
        "display_name": "Core Utilization",
        "unit": "ratio",
        "dimension": "area_cost",
        "polarity": "target_range",
    },
    "effective_std_cell_utilization": {
        "name": "effective_std_cell_utilization",
        "display_name": "Effective Cell Density",
        "unit": "ratio",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "core_physical_occupancy": {
        "name": "core_physical_occupancy",
        "display_name": "Core Physical Occupancy",
        "unit": "ratio",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "die_physical_occupancy": {
        "name": "die_physical_occupancy",
        "display_name": "Die Physical Occupancy",
        "unit": "ratio",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "Total io pins": {
        "name": "io_pin_count",
        "display_name": "IO Pin Count",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "trend_only",
    },
    "Total instances": {
        "name": "instance_count",
        "display_name": "Instance Count",
        "unit": "count",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "instance_area": {
        "name": "instance_area",
        "display_name": "Instance Area",
        "unit": "um^2",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "Total nets": {
        "name": "net_count",
        "display_name": "Net Count",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "trend_only",
    },
    "macro_count": {
        "name": "macro_count",
        "display_name": "Macro Count",
        "unit": "count",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "macro_area": {
        "name": "macro_area",
        "display_name": "Macro Area",
        "unit": "um^2",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "std_cell_count": {
        "name": "std_cell_count",
        "display_name": "Standard Cell Count",
        "unit": "count",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "std_cell_area": {
        "name": "std_cell_area",
        "display_name": "Standard Cell Area",
        "unit": "um^2",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "clock_count": {
        "name": "clock_count",
        "display_name": "Clock Cell Count",
        "unit": "count",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "clock_area": {
        "name": "clock_area",
        "display_name": "Clock Cell Area",
        "unit": "um^2",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "io_pad_count": {
        "name": "io_pad_count",
        "display_name": "IO Pad Count",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "trend_only",
    },
    "io_pad_area": {
        "name": "io_pad_area",
        "display_name": "IO Pad Area",
        "unit": "um^2",
        "dimension": "area_cost",
        "polarity": "trend_only",
    },
    "GP HPWL": {
        "name": "place_hpwl",
        "display_name": "Place HPWL",
        "unit": "um",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "DP HPWL": {
        "name": "place_hpwl",
        "display_name": "Place HPWL",
        "unit": "um",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "HPWL": {
        "name": "place_hpwl",
        "display_name": "Place HPWL",
        "unit": "um",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "GRWL": {
        "name": "place_grwl",
        "display_name": "Place GRWL",
        "unit": "um",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "FLUTE": {
        "name": "place_flute_wirelength",
        "display_name": "Place FLUTE Wirelength",
        "unit": "um",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "place_congestion_egr_overflow_total": {
        "name": "place_congestion_egr_overflow_total",
        "display_name": "Place EGR Overflow Total",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "place_congestion_egr_overflow_max": {
        "name": "place_congestion_egr_overflow_max",
        "display_name": "Place EGR Overflow Max",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "place_rudy_utilization_max": {
        "name": "place_rudy_utilization_max",
        "display_name": "Place RUDY Utilization Max",
        "unit": "ratio",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "place_lutrudy_utilization_max": {
        "name": "place_lutrudy_utilization_max",
        "display_name": "Place LUT-RUDY Utilization Max",
        "unit": "ratio",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "buffer_num": {
        "name": "cts_buffer_count",
        "display_name": "CTS Buffer Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "buffer_area": {
        "name": "cts_buffer_area",
        "display_name": "CTS Buffer Area",
        "unit": "um^2",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "clock_path_max_buffer": {
        "name": "clock_path_max_buffer",
        "display_name": "Clock Path Max Buffer",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "clock_path_min_buffer": {
        "name": "clock_path_min_buffer",
        "display_name": "Clock Path Min Buffer",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "trend_only",
    },
    "total_clock_wirelength": {
        "name": "clock_wirelength",
        "display_name": "Clock Wirelength",
        "unit": "um",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "max_clock_wirelength": {
        "name": "cts_clock_wirelength_max",
        "display_name": "CTS Max Clock Wirelength",
        "unit": "um",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "max_level_of_clock_tree": {
        "name": "cts_clock_tree_max_level",
        "display_name": "CTS Clock Tree Max Level",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "cts_worst_optimized_skew_ns": {
        "name": "cts_worst_optimized_skew_ns",
        "display_name": "CTS Worst Optimized Skew Estimate",
        "unit": "ns",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
        "confidence": "medium",
    },
    "cts_worst_max_insertion_latency_ns": {
        "name": "cts_worst_max_insertion_latency_ns",
        "display_name": "CTS Worst Max Insertion Latency Estimate",
        "unit": "ns",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
        "confidence": "medium",
    },
    "cts_skew_target_unmet_count": {
        "name": "cts_skew_target_unmet_count",
        "display_name": "CTS Skew Target Unmet Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
        "confidence": "medium",
    },
    "wire_len": {
        "name": "route_wirelength",
        "display_name": "Route Wirelength",
        "unit": "um",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "num_via": {
        "name": "route_via_count",
        "display_name": "Route Via Count",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "drc_num": {
        "name": "drc_count",
        "display_name": "DRC Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "lvs_count": {
        "name": "lvs_count",
        "display_name": "LVS Violation Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "antenna_violation_count": {
        "name": "antenna_violation_count",
        "display_name": "Antenna Violation Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "antenna_signal_net_count": {
        "name": "antenna_signal_net_count",
        "display_name": "Antenna Nets Analysed",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "trend_only",
    },
    "antenna_gate_pin_count": {
        "name": "antenna_gate_pin_count",
        "display_name": "Antenna Gate Pins With Area",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "trend_only",
    },
    "route_dr_total_violation_count": {
        "name": "route_dr_total_violation_count",
        "display_name": "Route DR Violations",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "route_dr_total_patch_count": {
        "name": "route_dr_total_patch_count",
        "display_name": "Route DR Patches",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "route_dr_total_wirelength": {
        "name": "route_dr_total_wirelength",
        "display_name": "Route DR Wirelength",
        "unit": "um",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "route_dr_total_via_count": {
        "name": "route_dr_total_via_count",
        "display_name": "Route DR Via Count",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "route_la_total_overflow": {
        "name": "route_la_total_overflow",
        "display_name": "Route LA Overflow",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "lower_is_better",
    },
    "route_la_total_demand": {
        "name": "route_la_total_demand",
        "display_name": "Route LA Demand",
        "unit": "count",
        "dimension": "routability_physical",
        "polarity": "trend_only",
    },
    "rcx_spef_file_count": {
        "name": "rcx_spef_file_count",
        "display_name": "RCX SPEF File Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "trend_only",
    },
    "rcx_expected_corner_count": {
        "name": "rcx_expected_corner_count",
        "display_name": "RCX Expected Corner Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "trend_only",
    },
    "rcx_missing_corner_count": {
        "name": "rcx_missing_corner_count",
        "display_name": "RCX Missing Corner Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "rcx_spef_parse_failure_count": {
        "name": "rcx_spef_parse_failure_count",
        "display_name": "RCX SPEF Parse Failure Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "rcx_worst_total_capacitance_ff": {
        "name": "rcx_worst_total_capacitance_ff",
        "display_name": "RCX Worst Total Capacitance",
        "unit": "fF",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "rcx_worst_coupling_capacitance_ff": {
        "name": "rcx_worst_coupling_capacitance_ff",
        "display_name": "RCX Worst Coupling Capacitance",
        "unit": "fF",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "rcx_worst_total_resistance_ohm": {
        "name": "rcx_worst_total_resistance_ohm",
        "display_name": "RCX Worst Total Resistance",
        "unit": "ohm",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
    "rcx_output_def_exists": {
        "name": "rcx_output_def_exists",
        "display_name": "RCX DEF Exists",
        "unit": "boolean",
        "dimension": "clock_robustness_dfm",
        "polarity": "higher_is_better",
    },
    "rcx_output_gds_exists": {
        "name": "rcx_output_gds_exists",
        "display_name": "RCX GDS Exists",
        "unit": "boolean",
        "dimension": "clock_robustness_dfm",
        "polarity": "higher_is_better",
    },
    "max_WNS": {
        "name": "sta_setup_wns",
        "display_name": "STA Setup WNS",
        "unit": "ns",
        "dimension": "timing",
        "polarity": "higher_is_better",
    },
    "max_TNS": {
        "name": "sta_setup_tns",
        "display_name": "STA Setup TNS",
        "unit": "ns",
        "dimension": "timing",
        "polarity": "higher_is_better",
    },
    "min_WNS": {
        "name": "sta_hold_wns",
        "display_name": "STA Hold WNS",
        "unit": "ns",
        "dimension": "timing",
        "polarity": "higher_is_better",
    },
    "min_TNS": {
        "name": "sta_hold_tns",
        "display_name": "STA Hold TNS",
        "unit": "ns",
        "dimension": "timing",
        "polarity": "higher_is_better",
    },
    "Frequency [MHz]": {
        "name": "sta_frequency_mhz",
        "display_name": "STA Frequency",
        "unit": "MHz",
        "dimension": "timing",
        "polarity": "higher_is_better",
    },
    "Suggested Frequency [MHz]": {
        "name": "sta_suggested_frequency_mhz",
        "display_name": "STA Suggested Frequency",
        "unit": "MHz",
        "dimension": "timing",
        "polarity": "trend_only",
    },
    "sta_corner_count": {
        "name": "sta_corner_count",
        "display_name": "STA Corner Count",
        "unit": "count",
        "dimension": "timing",
        "polarity": "trend_only",
    },
    "sta_expected_corner_count": {
        "name": "sta_expected_corner_count",
        "display_name": "STA Expected Corner Count",
        "unit": "count",
        "dimension": "timing",
        "polarity": "trend_only",
    },
    "sta_missing_corner_count": {
        "name": "sta_missing_corner_count",
        "display_name": "STA Missing Corner Count",
        "unit": "count",
        "dimension": "timing",
        "polarity": "lower_is_better",
    },
    "setup_violation_count": {
        "name": "sta_setup_violation_count",
        "display_name": "STA Setup Violation Count",
        "unit": "count",
        "dimension": "timing",
        "polarity": "lower_is_better",
    },
    "hold_violation_count": {
        "name": "sta_hold_violation_count",
        "display_name": "STA Hold Violation Count",
        "unit": "count",
        "dimension": "timing",
        "polarity": "lower_is_better",
    },
    "sta_max_transition_violation_count": {
        "name": "sta_max_transition_violation_count",
        "display_name": "STA Max Transition Violation Count",
        "unit": "count",
        "dimension": "timing",
        "polarity": "lower_is_better",
    },
    "sta_max_capacitance_violation_count": {
        "name": "sta_max_capacitance_violation_count",
        "display_name": "STA Max Capacitance Violation Count",
        "unit": "count",
        "dimension": "timing",
        "polarity": "lower_is_better",
    },
    "sta_max_fanout_violation_count": {
        "name": "sta_max_fanout_violation_count",
        "display_name": "STA Max Fanout Violation Count",
        "unit": "count",
        "dimension": "timing",
        "polarity": "lower_is_better",
    },
    "harden_gds_exists": {
        "name": "harden_gds_exists",
        "display_name": "Harden GDS Exists",
        "unit": "boolean",
        "dimension": "clock_robustness_dfm",
        "polarity": "higher_is_better",
    },
    "harden_lef_exists": {
        "name": "harden_lef_exists",
        "display_name": "Harden LEF Exists",
        "unit": "boolean",
        "dimension": "clock_robustness_dfm",
        "polarity": "higher_is_better",
    },
    "harden_lib_exists": {
        "name": "harden_lib_exists",
        "display_name": "Harden LIB Exists",
        "unit": "boolean",
        "dimension": "clock_robustness_dfm",
        "polarity": "higher_is_better",
    },
    "harden_artifact_missing_count": {
        "name": "harden_artifact_missing_count",
        "display_name": "Harden Missing Artifact Count",
        "unit": "count",
        "dimension": "clock_robustness_dfm",
        "polarity": "lower_is_better",
    },
}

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
        "sta_frequency_mhz",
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


def _scaled_qor_number(value, scale: float = 1.0):
    number = _qor_number(value)
    if number is None:
        return None

    scaled = float(number) * scale
    if not isfinite(scaled):
        return None
    if scale == 1.0:
        return int(scaled) if scaled.is_integer() else scaled

    rounded = round(scaled, 6)
    return int(rounded) if float(rounded).is_integer() else rounded


def _add_number_metric(metrics: dict, key: str, value, scale: float = 1.0) -> None:
    number = _scaled_qor_number(value, scale=scale)
    if number is not None:
        metrics[key] = number


def _route_layer_sort_key(layer: str) -> tuple[int, float | str, str]:
    layer_index = _qor_number(layer)
    if layer_index is None:
        return (1, layer, layer)
    return (0, float(layer_index), layer)


def _route_layer_metrics(route: dict, source_file) -> dict:
    la = measured_la(route)
    selected = select_dr(route)
    dr = selected.row if selected else {}

    la_maps = {
        "demand": la.get("routing_demand_map"),
        "overflow": la.get("routing_overflow_map"),
        "wirelength": la.get("routing_wire_length_map"),
        "via_count": la.get("cut_via_num_map"),
    }
    dr_maps = {
        "wirelength": dr.get("routing_wire_length_map"),
        "via_count": dr.get("cut_via_num_map"),
        "violation_count": dr.get("routing_violation_num_map"),
        "patch_count": dr.get("routing_patch_num_map"),
    }
    la_maps = {
        name: {str(layer): value for layer, value in values.items()}
        for name, values in la_maps.items()
        if isinstance(values, dict)
    }
    dr_maps = {
        name: {str(layer): value for layer, value in values.items()}
        for name, values in dr_maps.items()
        if isinstance(values, dict)
    }
    layers = sorted(
        {layer for values in (*la_maps.values(), *dr_maps.values()) for layer in values},
        key=_route_layer_sort_key,
    )

    records: list[dict[str, object]] = []
    for layer in layers:
        record: dict[str, object] = {"layer": layer}
        layer_index = _qor_number(layer)
        if layer_index is not None:
            record["layer_index"] = layer_index

        la_record = {
            name: number
            for name, values in la_maps.items()
            if (number := _qor_number(values.get(layer))) is not None
        }
        if la_record:
            record["la"] = la_record

        dr_record = {
            name: number
            for name, values in dr_maps.items()
            if (number := _qor_number(values.get(layer))) is not None
        }
        if dr_record:
            record["dr"] = dr_record
        records.append(record)

    return {
        "schema_version": 1,
        "source_file": str(source_file),
        "final_dr_iteration": _qor_number(dr.get("iter")),
        "layers": records,
    }


def _map_csv_statistics(source_file) -> dict:
    path = Path(source_file) if source_file else None
    statistics = {
        "source_file": str(path) if path is not None else "",
        "available": path is not None and path.is_file(),
    }
    if path is None or not path.is_file():
        statistics["available"] = False
        return statistics

    values = []
    row_count = 0
    column_count = 0
    try:
        with path.open(newline="", encoding="utf-8") as file:
            for row in csv_reader(file):
                if not row:
                    continue
                row_count += 1
                column_count = max(column_count, len(row))
                values.extend(number for value in row if (number := _qor_number(value)) is not None)
    except (OSError, UnicodeDecodeError):
        statistics["available"] = False
        return statistics

    statistics.update(
        {
            "row_count": row_count,
            "column_count": column_count,
            "value_count": len(values),
        }
    )
    if not values:
        return statistics

    max_value = max(values)
    nonzero_count = sum(value != 0 for value in values)
    top_count = max(1, ceil(len(values) * 0.05))
    top_values = sorted(values, reverse=True)[:top_count]
    high_bin_threshold = max_value * 0.9
    high_bin_count = sum(value >= high_bin_threshold for value in values) if max_value > 0 else 0
    statistics.update(
        {
            "nonzero_count": nonzero_count,
            "nonzero_ratio": nonzero_count / len(values),
            "max": max_value,
            "top_5_percent_average": sum(top_values) / len(top_values),
            "high_bin_threshold": high_bin_threshold,
            "high_bin_count": high_bin_count,
            "high_bin_ratio": high_bin_count / len(values),
        }
    )
    return statistics


def _place_map_metrics(map_data: dict, source_file) -> dict:
    records = []
    congestion = map_data.get("Congestion", {})
    congestion = congestion if isinstance(congestion, dict) else {}
    congestion_maps = congestion.get("map", {})
    congestion_maps = congestion_maps if isinstance(congestion_maps, dict) else {}
    for metric, directions in sorted(congestion_maps.items()):
        if not isinstance(directions, dict):
            continue
        for direction, csv_path in sorted(directions.items()):
            if not isinstance(csv_path, (str, Path)) or not csv_path:
                continue
            records.append(
                {
                    "group": "congestion",
                    "metric": metric,
                    "direction": direction,
                    **_map_csv_statistics(csv_path),
                }
            )

    density = map_data.get("Density", {})
    density = density if isinstance(density, dict) else {}
    for group, maps in sorted(density.items()):
        if not isinstance(maps, dict):
            continue
        for metric, csv_path in sorted(maps.items()):
            if not isinstance(csv_path, (str, Path)) or not csv_path:
                continue
            records.append(
                {
                    "group": group,
                    "metric": metric,
                    **_map_csv_statistics(csv_path),
                }
            )

    return {
        "schema_version": 1,
        "source_file": str(source_file),
        "top_average_definition": "mean of the highest 5 percent of valid bins",
        "high_bin_definition": "valid bins at or above 90 percent of the map peak",
        "maps": records,
    }


def _sta_path_group_metrics(summaries, corner_contexts: dict[str, dict] | None = None) -> dict:
    corner_contexts = corner_contexts or {}
    records = []
    for summary in summaries:
        payload = json_read(summary.path)
        path_groups = payload.get("path_groups", []) if isinstance(payload, dict) else []
        if not isinstance(path_groups, list):
            continue
        for path_group in path_groups:
            if not isinstance(path_group, dict):
                continue
            name = path_group.get("name")
            if not isinstance(name, str) or not name:
                continue
            record = {
                "corner": summary.corner,
                "path_group": name,
                "source_file": str(summary.path),
            }
            context = corner_contexts.get(summary.corner)
            if isinstance(context, dict):
                record["corner_context"] = context
            for analysis_type, fields in (
                ("setup", ("wns", "tns", "nvp", "frequency_mhz")),
                ("hold", ("wns", "tns", "nvp")),
            ):
                analysis = path_group.get(analysis_type)
                analysis = analysis if isinstance(analysis, dict) else {}
                values = {
                    field: number
                    for field in fields
                    if (number := _qor_number(analysis.get(field))) is not None
                }
                if values:
                    record[analysis_type] = values
            records.append(record)

    records.sort(key=lambda record: (record["path_group"], record["corner"]))
    aggregates = []
    for name in sorted({record["path_group"] for record in records}):
        group_records = [record for record in records if record["path_group"] == name]
        aggregate = {
            "path_group": name,
            "corner_count": len(group_records),
        }
        for analysis_type, fields in (
            ("setup", ("wns", "tns", "frequency_mhz", "nvp")),
            ("hold", ("wns", "tns", "nvp")),
        ):
            analysis = {}
            for field in fields:
                values = [
                    (record, record.get(analysis_type, {}).get(field))
                    for record in group_records
                    if _qor_number(record.get(analysis_type, {}).get(field)) is not None
                ]
                if not values:
                    continue
                if field == "nvp":
                    analysis["nvp_total"] = sum(value for _, value in values)
                    continue
                worst_record, worst_value = min(values, key=lambda item: item[1])
                key = "minimum_frequency_mhz" if field == "frequency_mhz" else f"worst_{field}"
                analysis[key] = worst_value
                analysis[f"{key}_corner"] = worst_record["corner"]
            if analysis:
                aggregate[analysis_type] = analysis
        aggregates.append(aggregate)

    return {
        "schema_version": 1,
        "source_files": [str(summary.path) for summary in summaries],
        "records": records,
        "path_groups": aggregates,
    }


def _sta_timing_issue_source_file(step: WorkspaceStep, path: Path) -> str:
    if step.directory is None:
        return str(path)
    try:
        return path.relative_to(step.directory).as_posix()
    except (TypeError, ValueError):
        return str(path)


def _sta_report_dir(step: WorkspaceStep, corner: str) -> Path | None:
    report = getattr(step, "report", None)
    return Path(report.dir) / corner if report and report.dir else None


def _sta_timing_artifact_paths_payload(step: WorkspaceStep, timing_artifacts) -> list[dict]:
    artifact_paths = []
    for artifact in sorted(timing_artifacts, key=lambda artifact: artifact.corner):
        feature_dir = artifact.path.parent
        report_dir = _sta_report_dir(step, artifact.corner)
        artifact_paths.append(
            {
                "corner": artifact.corner,
                "report_dir": (
                    _sta_timing_issue_source_file(step, report_dir)
                    if report_dir is not None
                    else ""
                ),
                "feature_dir": _sta_timing_issue_source_file(step, feature_dir),
                "qor_summary_file": _sta_timing_issue_source_file(
                    step,
                    feature_dir / STA_QOR_SUMMARY_FILENAME,
                ),
                "timing_paths_file": _sta_timing_issue_source_file(step, artifact.path),
            }
        )
    return artifact_paths


STA_TIMING_ISSUES_MAX_COUNT = 500
STA_TIMING_DOMINANT_STAGES_MAX_COUNT = 8


def _sta_timing_issues_payload(
    workspace: Workspace,
    step: WorkspaceStep,
    timing_artifacts,
    expected_paths: list[tuple[str, Path]],
    summaries: Sequence[StaQorSummary] = (),
) -> dict:
    issues = []
    source_files = []
    for artifact in timing_artifacts:
        source_file = _sta_timing_issue_source_file(step, artifact.path)
        source_files.append(source_file)
        for timing_path in artifact.paths:
            slack = _qor_number(timing_path.get("slack_ns"))
            if slack is None or slack >= STA_TIMING_NEAR_FAIL_SLACK_NS:
                continue
            stages = [stage for stage in timing_path.get("stages", []) if isinstance(stage, dict)]
            sorted_stages = sorted(
                stages,
                key=lambda stage: (
                    -(_qor_number(stage.get("incremental_delay_ns")) or 0.0),
                    str(stage.get("pin", "")),
                ),
            )
            dominant_stages = sorted_stages[:STA_TIMING_DOMINANT_STAGES_MAX_COUNT]
            analysis_type = timing_path["analysis_type"]
            path_id = timing_path["path_id"]
            launch_clock_delay = _qor_number(timing_path.get("launch_clock_network_delay_ns"))
            capture_clock_delay = _qor_number(timing_path.get("capture_clock_network_delay_ns"))
            issues.append(
                {
                    "issue_id": f"sta_timing:{artifact.corner}:{analysis_type}:{path_id}",
                    "severity": "critical" if slack < 0 else "warning",
                    "corner": artifact.corner,
                    "analysis_type": analysis_type,
                    "path_group": timing_path["path_group"],
                    "start_point": timing_path["start_point"],
                    "end_point": timing_path["end_point"],
                    "launch_clock": timing_path["launch_clock"],
                    "capture_clock": timing_path["capture_clock"],
                    "check_type": timing_path["check_type"],
                    "slack_ns": slack,
                    "arrival_ns": _qor_number(timing_path.get("arrival_ns")),
                    "required_ns": _qor_number(timing_path.get("required_ns")),
                    "cppr_ns": _qor_number(timing_path.get("cppr_ns")),
                    "launch_clock_network_delay_ns": launch_clock_delay,
                    "capture_clock_network_delay_ns": capture_clock_delay,
                    "clock_network_delay_delta_ns": (
                        capture_clock_delay - launch_clock_delay
                        if launch_clock_delay is not None and capture_clock_delay is not None
                        else None
                    ),
                    "source_file": source_file,
                    "dominant_stages": dominant_stages,
                    "total_stage_count": len(stages),
                    "stages_truncated": len(stages) > len(dominant_stages),
                }
            )

    artifacts = {artifact.corner: artifact for artifact in timing_artifacts}
    missing_corners = sorted(corner for corner, _ in expected_paths if corner not in artifacts)
    issues.sort(
        key=lambda issue: (
            issue["slack_ns"],
            issue["corner"],
            issue["analysis_type"],
            issue["issue_id"],
        )
    )
    total_issue_count = len(issues)
    bounded_issues = issues[:STA_TIMING_ISSUES_MAX_COUNT]
    # All negative paths are in the sorted issues, even beyond the presentation cap.
    details = defaultdict(list)
    for index, issue in enumerate(issues):
        if issue["slack_ns"] >= 0:
            break
        detail = {key: issue[key] for key in ("path_group", "start_point", "end_point", "slack_ns")}
        if index < len(bounded_issues):
            detail["issue_id"] = issue["issue_id"]
        details[issue["corner"], issue["analysis_type"]].append(detail)

    by_corner = {summary.corner: summary for summary in summaries}
    expected_corners = {corner for corner, _ in expected_paths}
    coverage = []
    violating_endpoints = []
    for corner in sorted(by_corner.keys() | artifacts.keys() | expected_corners):
        summary = by_corner.get(corner)
        report_dir = _sta_report_dir(step, corner)
        analyses: tuple[tuple[Literal["setup", "hold"], int | None], ...] = (
            ("setup", summary.setup_nvp if summary else None),
            ("hold", summary.hold_nvp if summary else None),
        )
        for analysis_type, total in analyses:
            entries, row = sta_violation_coverage(
                corner,
                analysis_type,
                report_dir,
                artifacts.get(corner),
                total,
                details[corner, analysis_type],
            )
            coverage.append(row)
            violating_endpoints.extend(entries)
    violating_endpoints.sort(
        key=itemgetter("slack_ns", "corner", "analysis_type", "path_group", "end_point")
    )
    totals = [row["total_violating_endpoints"] for row in coverage]
    return {
        "schema_version": 1,
        "tool": "ecc",
        "step": StepEnum.STA.value,
        "design": workspace.design.name,
        "near_fail_slack_ns": STA_TIMING_NEAR_FAIL_SLACK_NS,
        "source_files": sorted(source_files),
        "artifact_paths": _sta_timing_artifact_paths_payload(step, timing_artifacts),
        "missing_corners": missing_corners,
        "total_issue_count": total_issue_count,
        "issues_truncated": total_issue_count > len(bounded_issues)
        or any(row["details_truncated"] or row["endpoints_truncated"] for row in coverage),
        "issues": bounded_issues,
        "total_violating_endpoints": sum(totals) if totals and None not in totals else None,
        "reported_violating_endpoints": len(violating_endpoints),
        "endpoints_truncated": any(row["endpoints_truncated"] for row in coverage),
        "coverage": coverage,
        "violating_endpoints": violating_endpoints,
    }


def _save_sta_timing_issues(
    workspace: Workspace,
    step: WorkspaceStep,
    timing_artifacts,
    expected_paths: list[tuple[str, Path]],
    summaries: Sequence[StaQorSummary] = (),
) -> bool:
    output_path = getattr(step.analysis, "sta_timing_issues", None)
    if output_path is None:
        return True
    return json_write(
        file_path=output_path,
        data=_sta_timing_issues_payload(
            workspace=workspace,
            step=step,
            timing_artifacts=timing_artifacts,
            expected_paths=expected_paths,
            summaries=summaries,
        ),
        indent=None,
    )


def _existing_files_in(directory, pattern: str) -> list[Path]:
    try:
        path = Path(directory)
    except TypeError:
        return []

    if not path.is_dir():
        return []
    return sorted(item for item in path.glob(pattern) if item.is_file())


def _path_exists(path) -> bool:
    if path is None or path == "":
        return False
    return Path(path).is_file()


def _artifact_exists(primary_path, output_dir, pattern: str) -> int:
    if _path_exists(primary_path):
        return 1
    return 1 if _existing_files_in(output_dir, pattern) else 0


SPEF_CAPACITANCE_UNIT_TO_FF = {
    "F": 1.0e15,
    "MF": 1.0e12,
    "UF": 1.0e9,
    "NF": 1.0e6,
    "PF": 1.0e3,
    "FF": 1.0,
    "AF": 1.0e-3,
}
_SPEF_RESISTANCE_UNIT_TO_OHM = {
    "OHM": 1.0,
    "KOHM": 1.0e3,
    "MOHM": 1.0e6,
}


def spef_unit_scale(tokens: list[str], units: dict[str, float]) -> float | None:
    if len(tokens) != 3:
        return None
    multiplier = _qor_number(tokens[1])
    unit_scale = units.get(tokens[2].upper())
    if multiplier is None or multiplier <= 0 or unit_scale is None:
        return None
    return float(multiplier) * unit_scale


def spef_entry_value(tokens: list[str]) -> float | None:
    value = _qor_number(tokens[-1])
    if value is None or value < 0:
        return None
    return float(value)


def _rcx_spef_corner_name(workspace: Workspace, spef_path: Path) -> str:
    design_name = workspace.design.top_module or workspace.design.name
    from .spef_io import spef_logical_stem

    name = spef_logical_stem(spef_path)
    prefix = f"{design_name}_" if design_name else ""
    return name[len(prefix) :] if prefix and name.startswith(prefix) else name


def _rcx_signoff_metrics(
    workspace: Workspace,
    actual_spef_paths: list[Path],
    expected_spef_paths: list[Path],
    missing_spef_paths: list[Path],
    corner_summaries: list[dict],
    parse_failures: list[dict],
) -> dict:
    expected_corners = [
        _rcx_spef_corner_name(workspace, spef_path) for spef_path in expected_spef_paths
    ]
    missing_corners = [
        _rcx_spef_corner_name(workspace, spef_path) for spef_path in missing_spef_paths
    ]
    summaries_by_corner = {
        summary["corner"]: summary
        for summary in corner_summaries
        if isinstance(summary.get("corner"), str)
    }
    failures_by_corner = {
        failure["corner"]: failure
        for failure in parse_failures
        if isinstance(failure.get("corner"), str)
    }
    all_corners = sorted(
        {
            *expected_corners,
            *(_rcx_spef_corner_name(workspace, path) for path in actual_spef_paths),
        }
    )
    rc_corners = []
    for corner in all_corners:
        summary = summaries_by_corner.get(corner)
        if corner in failures_by_corner:
            availability = "unparseable"
            reason = failures_by_corner[corner].get("reason")
        elif summary is not None:
            availability = "available"
            reason = None
        else:
            availability = "missing"
            reason = "missing_spef"
        rc_corners.append(
            {
                "rc_corner": corner,
                "label": corner,
                "availability": availability,
                "reason": reason,
                **(
                    {
                        "total_capacitance_ff": summary["total_capacitance_ff"],
                        "coupling_capacitance_ff": summary["coupling_capacitance_ff"],
                        "total_resistance_ohm": summary["total_resistance_ohm"],
                    }
                    if summary is not None
                    else {}
                ),
            }
        )

    configured_or_produced = bool(expected_spef_paths or actual_spef_paths)
    if not configured_or_produced:
        coverage_status = "unavailable"
    elif missing_corners or parse_failures:
        coverage_status = "incomplete"
    else:
        coverage_status = "pass"
    envelope_status = (
        "pass" if corner_summaries else "incomplete" if configured_or_produced else "unavailable"
    )
    return {
        "schema_version": 1,
        "coverage": {
            "status": coverage_status,
            "expected_count": (
                len(expected_spef_paths) if expected_spef_paths else len(actual_spef_paths)
            ),
            "available_count": len(corner_summaries),
            "missing_count": len(missing_corners),
            "unparseable_count": len(parse_failures),
            "missing_corners": missing_corners,
            "unparseable_corners": sorted(failures_by_corner),
        },
        "rc_corners": rc_corners,
        "parasitic_envelope": {
            "status": envelope_status,
            "worst_total_capacitance_ff": max(
                (summary["total_capacitance_ff"] for summary in corner_summaries),
                default=None,
            ),
            "worst_coupling_capacitance_ff": max(
                (summary["coupling_capacitance_ff"] for summary in corner_summaries),
                default=None,
            ),
            "worst_total_resistance_ohm": max(
                (summary["total_resistance_ohm"] for summary in corner_summaries),
                default=None,
            ),
        },
    }


def save_rcx_spef_feature_facts(workspace: Workspace, step: EccStep) -> bool:
    """Persist bounded RCX electrical summaries before QoR analysis reads them."""
    from .rcx_artifacts import published_rcx_summary_path
    from .spef_io import (
        find_spef_files,
        load_rcx_summary,
        read_spef_electrical_summary,
        spef_candidates,
        spef_logical_stem,
        verify_spef_against_summary,
    )

    output_dir = step.output.dir or ""
    summary_path = published_rcx_summary_path(workspace, step)
    entries = None
    invalid_summary = False
    try:
        if summary_path is not None and (summary_path.exists() or summary_path.is_symlink()):
            entries = load_rcx_summary(summary_path)
    except (ValueError, OSError):
        invalid_summary = True

    # Keep invalid files visible for per-corner verification against a native summary.
    discover = spef_candidates if invalid_summary or entries is not None else find_spef_files
    actual_spef_paths = discover(Path(output_dir)) if output_dir else []
    expected_spef_paths = [Path(p) for p in step.output.spef if p]
    present = {spef_logical_stem(path) for path in actual_spef_paths}
    missing_spef_paths = [p for p in expected_spef_paths if spef_logical_stem(p) not in present]
    corner_summaries = []
    parse_failures = []
    for spef_path in actual_spef_paths:
        corner = _rcx_spef_corner_name(workspace, spef_path)
        if invalid_summary:
            parse_failures.append({"corner": corner, "reason": "invalid_rcx_summary"})
            continue
        if entries is None:
            summary = read_spef_electrical_summary(spef_path)
        else:
            try:
                summary = verify_spef_against_summary(spef_path, entries).electrical
            except (ValueError, OSError):
                summary = None
        if summary is None:
            parse_failures.append({"corner": corner, "reason": "invalid_spef"})
            continue
        corner_summaries.append({"corner": corner, **summary})

    total_capacitances = [summary["total_capacitance_ff"] for summary in corner_summaries]
    coupling_capacitances = [summary["coupling_capacitance_ff"] for summary in corner_summaries]
    total_resistances = [summary["total_resistance_ohm"] for summary in corner_summaries]
    facts = {
        "spef_file_count": len(actual_spef_paths),
        "expected_corner_count": (
            len(expected_spef_paths) if expected_spef_paths else len(actual_spef_paths)
        ),
        "missing_corner_count": len(missing_spef_paths),
        "output_def_exists": _artifact_exists(step.output.def_ or "", output_dir, "*_rcx.def.gz"),
        "output_gds_exists": _artifact_exists(
            getattr(step.output, "gds", "") or "", output_dir, "*.gds"
        ),
        "electrical_summary": {
            "schema_version": 1,
            "parsed_corner_count": len(corner_summaries),
            "parse_failure_count": len(parse_failures),
            "corners": corner_summaries,
            "parse_failures": parse_failures,
            "worst_total_capacitance_ff": max(total_capacitances, default=None),
            "worst_coupling_capacitance_ff": max(coupling_capacitances, default=None),
            "worst_total_resistance_ohm": max(total_resistances, default=None),
        },
        "signoff_metrics": _rcx_signoff_metrics(
            workspace=workspace,
            actual_spef_paths=actual_spef_paths,
            expected_spef_paths=expected_spef_paths,
            missing_spef_paths=missing_spef_paths,
            corner_summaries=corner_summaries,
            parse_failures=parse_failures,
        ),
    }
    return save_step_feature_facts(step, "rcx", facts)


def save_cts_timing_feature_facts(step: WorkspaceStep, timing_quality: dict) -> bool:
    """Merge iCTS post-optimization FastSTA timing facts into CTS feature data."""
    if not isinstance(timing_quality, dict):
        return False
    feature_path = getattr(step.feature, "step", None)
    if feature_path is None:
        return False
    feature = json_read(feature_path)
    cts = feature.get(StepEnum.CTS.value) if isinstance(feature, dict) else None
    cts = cts if isinstance(cts, dict) else {}
    return save_step_feature_facts(
        step,
        StepEnum.CTS.value,
        {**cts, "timing_quality": timing_quality},
    )


def save_step_feature_facts(step: WorkspaceStep, key: str, facts: dict) -> bool:
    feature_path = getattr(step.feature, "step", None)
    if feature_path is None:
        return False
    from chipcompiler.utility import JsonReadError, json_read_strict

    try:
        existing = json_read_strict(feature_path)
    except (FileNotFoundError, JsonReadError):
        existing = {}
    payload = existing if isinstance(existing, dict) else {}
    payload[key] = facts
    return json_write(file_path=feature_path, data=payload)


STA_QOR_CORNER_FIELDS = {
    "max_WNS": "sta_worst_setup_corner",
    "max_TNS": "sta_worst_setup_tns_corner",
    "min_WNS": "sta_worst_hold_corner",
    "min_TNS": "sta_worst_hold_tns_corner",
    "Frequency [MHz]": "sta_worst_frequency_corner",
    "setup_violation_count": "sta_corner_scope",
    "hold_violation_count": "sta_corner_scope",
    "sta_corner_count": "sta_corner_scope",
    "sta_expected_corner_count": "sta_corner_scope",
    "sta_missing_corner_count": "sta_corner_scope",
    **dict.fromkeys(STA_DRV_METRIC_IDS, "sta_corner_scope"),
}
STA_TIMING_NEAR_FAIL_SLACK_NS = 0.05
_PROCESS_CORNER_PATTERN = re.compile(r"(?:^|[_./-])(tt|ss|ff|sf|fs)(?=[_./-]|$)", re.IGNORECASE)
_VOLTAGE_PATTERN = re.compile(r"(?:^|[_./-])(\d+p\d+)(?=[_./-]|$)", re.IGNORECASE)


def _liberty_process_corner(paths) -> str:
    corners = {
        match.group(1).upper()
        for path in paths
        if isinstance(path, str)
        for match in [_PROCESS_CORNER_PATTERN.search(path)]
        if match is not None
    }
    if len(corners) == 1:
        return next(iter(corners))
    return "mixed" if corners else "unknown"


def _liberty_voltage(paths) -> float | None:
    voltages = {
        float(match.group(1).lower().replace("p", "."))
        for path in paths
        if isinstance(path, str)
        for match in [_VOLTAGE_PATTERN.search(path)]
        if match is not None
    }
    return next(iter(voltages)) if len(voltages) == 1 else None


def _format_signoff_corner_label(
    configured_role: str,
    process_corner: str,
    voltage_v: float | None,
    temperature_c,
    rc_corner: str,
) -> str:
    voltage = f"{voltage_v:g} V" if voltage_v is not None else "voltage unknown"
    temperature = _qor_number(temperature_c)
    temperature_text = f"{temperature:g} C" if temperature is not None else "temperature unknown"
    return " - ".join(
        (
            configured_role,
            process_corner,
            voltage,
            temperature_text,
            rc_corner,
        )
    )


def _sta_group_status(coverage_status: str, first_value, second_value, violation_count) -> str:
    if first_value is None or second_value is None or violation_count is None:
        return "unavailable" if coverage_status == "unavailable" else "incomplete"
    if first_value < 0 or second_value < 0 or violation_count > 0:
        return "blocked"
    return "pass" if coverage_status == "pass" else "incomplete"


def _sta_frequency_status(coverage_status: str, frequency) -> str:
    if frequency is None:
        return "unavailable" if coverage_status == "unavailable" else "incomplete"
    return "pass" if coverage_status == "pass" else "incomplete"


def _sta_signoff_metrics(
    workspace: Workspace,
    step: WorkspaceStep,
    qor_paths: list[tuple[str, Path]],
    summaries,
    setup_wns,
    setup_corner: str,
    setup_tns,
    setup_tns_corner: str,
    setup_violation_count,
    hold_wns,
    hold_corner: str,
    hold_tns,
    hold_tns_corner: str,
    hold_violation_count,
    frequency,
    frequency_corner: str,
    drv_counts: dict | None = None,
) -> dict:
    sta_data = json_read(workspace.config.get(StepEnum.STA.value, ""))
    sta_data = sta_data if isinstance(sta_data, dict) else {}
    expected_paths_by_corner = dict(qor_paths)
    summaries_by_corner = {summary.corner: summary for summary in summaries}
    corners = []
    for signoff_group in sta_data.get("signoff", []):
        if not isinstance(signoff_group, dict):
            continue
        for configured_role, rc_corners in signoff_group.items():
            if isinstance(rc_corners, str):
                rc_corners = [rc_corners]
            if not isinstance(rc_corners, list):
                continue
            for rc_corner in rc_corners:
                if not isinstance(rc_corner, str) or not rc_corner:
                    continue
                liberty = select_liberty_group(
                    sta_data.get("liberty", []), configured_role, rc_corner
                )
                if liberty is None:
                    continue
                temperature_c = _qor_number(liberty.get("temperature"))
                liberty_paths = liberty.get("path", [])
                if isinstance(liberty_paths, str):
                    liberty_paths = [liberty_paths]
                liberty_paths = liberty_paths if isinstance(liberty_paths, list) else []
                process_corner = _liberty_process_corner(liberty_paths)
                voltage_v = _liberty_voltage(liberty_paths)
                sta_corner = (
                    f"{configured_role}_{temperature_token(liberty.get('temperature'))}/{rc_corner}"
                )
                expected_path = expected_paths_by_corner.get(sta_corner)
                summary = summaries_by_corner.get(sta_corner)
                if summary is not None:
                    availability = "available"
                    reason = None
                elif expected_path is not None and expected_path.is_file():
                    availability = "unparseable"
                    reason = "invalid_qor_summary"
                else:
                    availability = "missing"
                    reason = "missing_qor_summary"
                corners.append(
                    {
                        "sta_corner": sta_corner,
                        "configured_role": configured_role,
                        "process_corner": process_corner,
                        "voltage_v": voltage_v,
                        "temperature_c": temperature_c,
                        "rc_corner": rc_corner,
                        "label": _format_signoff_corner_label(
                            configured_role,
                            process_corner,
                            voltage_v,
                            temperature_c,
                            rc_corner,
                        ),
                        "availability": availability,
                        "reason": reason,
                        "summary_file": _relative_step_path(step, expected_path),
                    }
                )

    available_corners = [corner for corner in corners if corner["availability"] == "available"]
    missing_corners = [
        corner["sta_corner"] for corner in corners if corner["availability"] == "missing"
    ]
    unparseable_corners = [
        corner["sta_corner"] for corner in corners if corner["availability"] == "unparseable"
    ]
    if not corners:
        coverage_status = "unavailable"
    elif missing_corners or unparseable_corners:
        coverage_status = "incomplete"
    else:
        coverage_status = "pass"

    setup_status = _sta_group_status(coverage_status, setup_wns, setup_tns, setup_violation_count)
    hold_status = _sta_group_status(coverage_status, hold_wns, hold_tns, hold_violation_count)
    frequency_status = _sta_frequency_status(coverage_status, frequency)
    drv_counts = drv_counts or {}
    drv_values = [drv_counts.get(metric_id) for metric_id in STA_DRV_METRIC_IDS]
    if any(value is None for value in drv_values):
        drv_status = "unavailable" if coverage_status == "unavailable" else "incomplete"
    elif any(value is not None and value > 0 for value in drv_values):
        drv_status = "blocked"
    else:
        drv_status = "pass" if coverage_status == "pass" else "incomplete"
    return {
        "schema_version": 1,
        "coverage": {
            "status": coverage_status,
            "expected_count": len(corners),
            "available_count": len(available_corners),
            "missing_count": len(missing_corners),
            "unparseable_count": len(unparseable_corners),
            "missing_corners": missing_corners,
            "unparseable_corners": unparseable_corners,
        },
        "corners": corners,
        "setup": {
            "status": setup_status,
            "worst_wns_ns": setup_wns,
            "worst_wns_corner": setup_corner or None,
            "worst_tns_ns": setup_tns,
            "worst_tns_corner": setup_tns_corner or None,
            "violation_count": setup_violation_count,
        },
        "hold": {
            "status": hold_status,
            "worst_wns_ns": hold_wns,
            "worst_wns_corner": hold_corner or None,
            "worst_tns_ns": hold_tns,
            "worst_tns_corner": hold_tns_corner or None,
            "violation_count": hold_violation_count,
        },
        "frequency": {
            "status": frequency_status,
            "minimum_mhz": frequency,
            "corner": frequency_corner or None,
        },
        "drv": {
            "status": drv_status,
            "max_transition_violation_count": drv_counts.get("sta_max_transition_violation_count"),
            "max_capacitance_violation_count": drv_counts.get(
                "sta_max_capacitance_violation_count"
            ),
            "max_fanout_violation_count": drv_counts.get("sta_max_fanout_violation_count"),
        },
    }


def _sta_qor_record_corner(step_metrics: StepMetrics, legacy_name: str) -> str | None:
    corner_key = STA_QOR_CORNER_FIELDS.get(legacy_name)
    if corner_key is None:
        return None

    corner = step_metrics.data.get(corner_key)
    return corner if isinstance(corner, str) and corner else None


def _sta_qor_source_file(step: WorkspaceStep) -> str | None:
    feature_dir = step.feature.dir
    if feature_dir is None or feature_dir == "":
        return None
    return str(Path(feature_dir) / "**" / STA_QOR_SUMMARY_FILENAME)


def _relative_step_path(step: WorkspaceStep, path) -> str | None:
    if path is None or path == "" or step.directory is None:
        return None
    try:
        candidate = Path(path)
        rel = candidate.relative_to(step.directory)
        if ".." in rel.parts or not candidate.resolve().is_relative_to(step.directory.resolve()):
            return None
        return rel.as_posix()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _normalise_feature_paths(step: WorkspaceStep, value):
    if isinstance(value, Path):
        return _relative_step_path(step, value) or ""
    if isinstance(value, list):
        return [_normalise_feature_paths(step, item) for item in value]
    if isinstance(value, dict):
        normalised = {}
        for key, item in value.items():
            if key in {"source_file", "feature_source", "source_files"}:
                if isinstance(item, list):
                    normalised[key] = [_relative_step_path(step, path) or "" for path in item]
                else:
                    normalised[key] = _relative_step_path(step, item) or ""
            else:
                normalised[key] = _normalise_feature_paths(step, item)
        return normalised
    return value


def _metric_scope_and_roles(step: WorkspaceStep, metric_id: str) -> tuple[str, str, str]:
    scope = step.name.lower().replace(" ", "_")
    project_role = "trend"
    step_role = "secondary"

    if step.name == StepEnum.SYNTHESIS.value:
        scope = "synthesis"
        step_role = "primary"
    elif step.name == StepEnum.POST_FLOORPLAN.value:
        scope = "floorplan"
        step_role = "primary"
    elif step.name == StepEnum.PLACEMENT.value:
        scope = "placement"
        step_role = "primary" if metric_id.startswith("place_") else "secondary"
    elif step.name == StepEnum.CTS.value:
        scope = "cts"
        step_role = (
            "primary"
            if metric_id.startswith("cts_") or metric_id == "clock_wirelength"
            else "secondary"
        )
    elif step.name == StepEnum.LEGALIZATION.value:
        scope = "legalization"
        step_role = "primary"
    elif step.name == StepEnum.ROUTING.value:
        scope = "final_route"
        project_role = "final"
        step_role = "primary"
    elif step.name == StepEnum.DRC.value:
        scope = "final_drc"
        project_role = "gate" if metric_id == "drc_count" else "final"
        step_role = "primary"
    elif step.name == StepEnum.LVS.value:
        scope = "final_lvs"
        project_role = "gate" if metric_id == "lvs_count" else "final"
        step_role = "primary"
    elif step.name == StepEnum.ANTENNA_CHECK.value:
        scope = "final_antenna"
        project_role = "gate" if metric_id == "antenna_violation_count" else "final"
        step_role = "primary"
    elif step.name == StepEnum.RCX.value:
        scope = "signoff_rcx"
        project_role = "gate" if metric_id == "rcx_missing_corner_count" else "final"
        step_role = "primary"
    elif step.name == StepEnum.STA.value:
        scope = "all_configured_corners"
        project_role = (
            "gate"
            if metric_id
            in {
                "sta_setup_wns",
                "sta_setup_tns",
                "sta_hold_wns",
                "sta_hold_tns",
                "sta_setup_violation_count",
                "sta_hold_violation_count",
                "sta_missing_corner_count",
                *STA_DRV_METRIC_IDS,
            }
            else "final"
        )
        step_role = "primary"
    elif step.name == StepEnum.POWER_ANALYSIS.value:
        scope = "power_analysis"
        step_role = "primary"
    elif step.name == StepEnum.HARDEN.value:
        scope = "final_delivery"
        project_role = "final"
        step_role = "primary"

    return scope, project_role, step_role


def _metric_analysis_group_and_rating(
    step: WorkspaceStep, metric_id: str, project_role: str, direction: str
) -> tuple[str, dict]:
    rating = {
        "gate": project_role == "gate",
        "score": direction != "trend_only",
        "trend": True,
    }
    group = f"{step.name.lower()}_metrics"
    if metric_id in {"runtime_seconds", "peak_memory_mb"}:
        return "runtime", {"gate": False, "score": False, "trend": True}
    if step.name == StepEnum.RCX.value:
        if metric_id in {"rcx_output_def_exists", "rcx_output_gds_exists"}:
            return "rcx_output_artifacts", {
                "gate": False,
                "score": False,
                "trend": True,
            }
        if metric_id in {
            "rcx_spef_file_count",
            "rcx_expected_corner_count",
            "rcx_missing_corner_count",
        }:
            return "rcx_corner_coverage", {"gate": True, "score": False, "trend": True}
        if metric_id == "rcx_spef_parse_failure_count":
            return "rcx_parse_health", {"gate": True, "score": False, "trend": True}
        if metric_id.startswith("rcx_worst_"):
            return "rcx_parasitic_envelope", {
                "gate": False,
                "score": False,
                "trend": True,
            }
    if step.name == StepEnum.STA.value:
        if metric_id in {
            "sta_corner_count",
            "sta_expected_corner_count",
            "sta_missing_corner_count",
        }:
            return "sta_signoff_coverage", {"gate": True, "score": False, "trend": True}
        if metric_id in {
            "sta_setup_wns",
            "sta_setup_tns",
            "sta_setup_violation_count",
        }:
            return "sta_setup_closure", {"gate": True, "score": True, "trend": True}
        if metric_id in {
            "sta_hold_wns",
            "sta_hold_tns",
            "sta_hold_violation_count",
        }:
            return "sta_hold_closure", {"gate": True, "score": True, "trend": True}
        if metric_id in STA_DRV_METRIC_IDS:
            return "sta_drv_closure", {"gate": True, "score": False, "trend": True}
        if metric_id == "sta_frequency_mhz":
            return "sta_frequency_margin", {"gate": False, "score": True, "trend": True}
        if metric_id == "sta_suggested_frequency_mhz":
            return "sta_frequency_margin", {"gate": False, "score": False, "trend": True}
    return group, rating


def _sta_corner_context(step: WorkspaceStep, corner: str | None) -> dict | None:
    if step.name != StepEnum.STA.value or not corner:
        return None
    feature = feature_data(step, getattr(step.feature, "step", "") or "")
    sta = feature.get("sta") if isinstance(feature, dict) else None
    signoff_metrics = sta.get("signoff_metrics") if isinstance(sta, dict) else None
    corners = signoff_metrics.get("corners") if isinstance(signoff_metrics, dict) else None
    if not isinstance(corners, list):
        return None
    for item in corners:
        if isinstance(item, dict) and item.get("sta_corner") == corner:
            return {
                key: item.get(key)
                for key in (
                    "configured_role",
                    "process_corner",
                    "voltage_v",
                    "temperature_c",
                    "rc_corner",
                    "label",
                )
            }
    return None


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
        feature_path = (
            Path(feature_dir) / f"{StepEnum.POWER_ANALYSIS.value}.step.json"
            if feature_dir
            else None
        )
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
            feature_path = (
                Path(feature_dir) / f"{StepEnum.POWER_ANALYSIS.value}.step.json"
                if feature_dir
                else None
            )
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

    for record in _run_feature_qor_records(step):
        if _is_feature_source(record.get("source")):
            records.append(record)
        else:
            invalid_metric_source_ids.append(record["id"])
    if step.name == StepEnum.STA.value:
        feature_path = getattr(step.feature, "step", None)
        source_path = _relative_step_path(step, feature_path)
        if feature_path is not None and source_path is not None:
            target_record = target_frequency_record(json_read(feature_path), source_path)
            if target_record is not None:
                records.append(target_record)
    records.extend(phase_records(step))
    records.sort(key=lambda record: record["id"])
    details = []
    invalid_detail_ids = []
    for detail in [*_qor_detail_records(step, step_metrics), *phase_details(step)]:
        if _is_feature_source(detail.get("feature_source")):
            details.append(detail)
        else:
            invalid_detail_ids.append(detail["id"])
    timing_constraints = _timing_constraint_context(step)
    sources = []
    seen_sources = set()
    source_records = [*records, *details]
    if timing_constraints is not None and _is_feature_source(timing_constraints["source"]):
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

    payload = {
        "schema_version": 3,
        "analysis_revision": QOR_ANALYSIS_REVISION,
        "tool": step.tool,
        "step": step.name,
        "design": workspace.design.name,
        "status": "success",
        "metrics": records,
        "details": details,
        "sources": sources,
        "integrity": {
            "status": (
                "pass" if not invalid_metric_source_ids and not invalid_detail_ids else "incomplete"
            ),
            "invalid_metric_source_ids": sorted(set(invalid_metric_source_ids)),
            "invalid_detail_ids": sorted(set(invalid_detail_ids)),
        },
    }
    if timing_constraints is not None and _is_feature_source(timing_constraints["source"]):
        payload["context"] = {"timing_constraints": timing_constraints}
    return payload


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
    from chipcompiler.data import StateEnum

    flow = getattr(workspace, "flow", None)
    if flow is None or not flow.steps():
        return True
    flow_step = flow.get_step(step_name)
    if flow_step is None:
        return False
    return flow_step.get("state") == StateEnum.Success.value


def _harden_signoff_source(workspace: Workspace, source_step: str) -> dict:
    summary_path = StepDirectories.of(workspace).path(source_step) / "analysis" / "qor_summary.json"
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

    for spec in ():
        source = _harden_signoff_source(workspace, spec["step"])
        passed = _harden_source_passed(source, spec["required_hard_gates"])
        diagnosis = _harden_source_reason(source, spec["label"])
        analysis_source = {
            "kind": "analysis",
            "path": f"{spec['step']}_ecc/analysis/qor_summary.json",
            "selector": "/status",
        }
        sources.append(
            {
                "id": spec["id"],
                "step": source["step"],
                "analysis_file": "qor_summary.json",
                "available": source["available"],
                "flow_completed": source["flow_completed"],
                "status": source["status"],
            }
        )
        hard_gates.append(
            {
                "id": spec["id"],
                "passed": passed,
                "metric": f"{spec['step']}_qor_summary",
                "threshold": "pass",
                "actual": source["status"],
                "evidence": _qor_evidence(
                    source=analysis_source,
                    operator="==",
                    threshold="pass",
                    diagnosis=diagnosis,
                ),
            }
        )
        if not passed:
            blocking_issues.append(
                {
                    "metric_id": spec["id"],
                    "display_name": spec["label"],
                    "value": source["status"],
                    "reason": diagnosis,
                    "evidence": _qor_evidence(
                        source=analysis_source,
                        operator="==",
                        threshold="pass",
                        diagnosis=diagnosis,
                    ),
                }
            )

    values = {record.get("id"): _qor_number(record.get("value")) for record in records}
    artifact_missing_count = values.get("harden_artifact_missing_count")
    artifacts_complete = artifact_missing_count == 0
    source_gates_passed = all(gate["passed"] for gate in hard_gates)
    package_complete = artifacts_complete and source_gates_passed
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
        "metrics_file": "qor_metrics.json",
    }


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


def save_qor_metrics(
    workspace: Workspace,
    step: WorkspaceStep,
    step_metrics: StepMetrics,
    *,
    qor_metrics: dict | None = None,
) -> bool:
    qor_metrics_path = step.analysis.qor_metrics
    if qor_metrics_path is None:
        return True

    payload = (
        qor_metrics
        if qor_metrics is not None
        else build_qor_metrics_payload(
            workspace=workspace,
            step=step,
            step_metrics=step_metrics,
        )
    )
    return json_write(
        file_path=qor_metrics_path,
        data=payload,
        indent=None,
    )


def save_qor_summary(
    workspace: Workspace,
    step: WorkspaceStep,
    step_metrics: StepMetrics,
    *,
    qor_metrics: dict | None = None,
) -> bool:
    qor_summary_path = step.analysis.qor_summary
    if qor_summary_path is None:
        return True

    return json_write(
        file_path=qor_summary_path,
        data=build_qor_summary_payload(
            workspace=workspace,
            step=step,
            step_metrics=step_metrics,
            qor_metrics=qor_metrics,
        ),
        indent=2,
    )


def save_qor_hotspots(
    workspace: Workspace,
    step: WorkspaceStep,
    step_metrics: StepMetrics,
    *,
    qor_metrics: dict | None = None,
) -> bool:
    qor_hotspots_path = step.analysis.qor_hotspots
    if qor_hotspots_path is None:
        return True

    return json_write(
        file_path=qor_hotspots_path,
        data=build_qor_hotspots_payload(
            workspace=workspace,
            step=step,
            step_metrics=step_metrics,
            qor_metrics=qor_metrics,
        ),
        indent=2,
    )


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
    path = Path(step.feature.dir) / "power_analysis.step.json"
    path = local_feature(step, path)
    if path is None:
        return None
    summary = read_power_step_summary_json(path)
    if summary is None:
        return None
    metrics = {
        "Power internal [uW]": summary.internal_uw,
        "Power switching [uW]": summary.switching_uw,
        "Power dynamic [uW]": summary.dynamic_uw,
        "Power leakage [uW]": summary.leakage_uw,
    }
    return _finish_step_metrics(workspace, step, StepMetrics(), metrics)


def build_metrics_db(workspace: Workspace, step: EccStep) -> dict:
    # db summary matrics
    metrics = {}

    metrics["Tool"] = step.tool

    data = feature_data(step, getattr(step.feature, "db", "") or "")
    if isinstance(data, dict):
        layout = data.get("Design Layout", {})
        statistics = data.get("Design Statis", {})
        layout = layout if isinstance(layout, dict) else {}
        statistics = statistics if isinstance(statistics, dict) else {}

        for label, key, decimals in (
            ("Die area [μm^2]", "die_area", 3),
            ("Core area [μm^2]", "core_area", 3),
            ("Die width [um]", "die_bounding_width", None),
            ("Die height [um]", "die_bounding_height", None),
            ("Die util", "die_usage", None),
            ("Core util", "core_usage", None),
            ("die_physical_occupancy", "die_physical_occupancy", None),
            ("core_physical_occupancy", "core_physical_occupancy", None),
            ("effective_std_cell_utilization", "std_cell_utilization", None),
        ):
            value = _qor_number(layout.get(key))
            if value is None:
                continue
            if decimals is not None:
                value = round(value, decimals)
            metrics[label] = f"{value}"

        for label, key in (
            ("Total io pins", "num_iopins"),
            ("Total instances", "num_instances"),
            ("Total nets", "num_nets"),
        ):
            _add_number_metric(metrics, label, statistics.get(key))

        instances = data.get("Instances", {})
        instances = instances if isinstance(instances, dict) else {}
        for metric_id, instance_kind, key in (
            ("instance_area", "total", "area"),
            ("macro_count", "macros", "num"),
            ("macro_area", "macros", "area"),
            ("std_cell_count", "logic", "num"),
            ("std_cell_area", "logic", "area"),
            ("clock_count", "clock", "num"),
            ("clock_area", "clock", "area"),
            ("io_pad_count", "iopads", "num"),
            ("io_pad_area", "iopads", "area"),
        ):
            values = instances.get(instance_kind, {})
            if isinstance(values, dict):
                _add_number_metric(metrics, metric_id, values.get(key))

    return metrics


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
    """
    Build STA multi-corner timing summary metrics.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    metrics = {}
    metrics.update(build_metrics_db(workspace, step))

    feature_dir = Path(step.feature.dir or "")
    qor_paths = sta_qor_summary_paths(workspace, feature_dir)
    summaries = [
        summary
        for corner, feature_path in qor_paths
        if (summary := read_sta_qor_summary(corner, feature_path)) is not None
    ]
    timing_paths = sta_timing_paths_paths(workspace, feature_dir)
    timing_artifacts = [
        artifact
        for corner, feature_path in timing_paths
        if (artifact := read_sta_timing_paths(corner, feature_path)) is not None
    ]
    if not _save_sta_timing_issues(
        workspace=workspace,
        step=step,
        timing_artifacts=timing_artifacts,
        expected_paths=timing_paths,
        summaries=summaries,
    ):
        return None
    setup_wns = None
    setup_tns = None
    setup_corner = ""
    setup_tns_corner = ""
    hold_wns = None
    hold_tns = None
    hold_corner = ""
    hold_tns_corner = ""
    frequency = None
    frequency_corner = ""
    setup_violation_count = None
    hold_violation_count = None

    for summary in summaries:
        if summary.setup_wns is not None and (setup_wns is None or summary.setup_wns < setup_wns):
            setup_wns = summary.setup_wns
            setup_corner = summary.corner
        if summary.setup_tns is not None and (setup_tns is None or summary.setup_tns < setup_tns):
            setup_tns = summary.setup_tns
            setup_tns_corner = summary.corner
        if summary.hold_wns is not None and (hold_wns is None or summary.hold_wns < hold_wns):
            hold_wns = summary.hold_wns
            hold_corner = summary.corner
        if summary.hold_tns is not None and (hold_tns is None or summary.hold_tns < hold_tns):
            hold_tns = summary.hold_tns
            hold_tns_corner = summary.corner
        if summary.frequency_mhz is not None and (
            frequency is None or summary.frequency_mhz < frequency
        ):
            frequency = summary.frequency_mhz
            frequency_corner = summary.corner
    if summaries and len(summaries) == len(qor_paths):
        if all(summary.setup_nvp is not None for summary in summaries):
            setup_violation_count = sum(s.setup_nvp for s in summaries if s.setup_nvp is not None)
        if all(summary.hold_nvp is not None for summary in summaries):
            hold_violation_count = sum(s.hold_nvp for s in summaries if s.hold_nvp is not None)

    _add_number_metric(metrics, "max_WNS", setup_wns)
    _add_number_metric(metrics, "max_TNS", setup_tns)
    _add_number_metric(metrics, "min_WNS", hold_wns)
    _add_number_metric(metrics, "min_TNS", hold_tns)
    _add_number_metric(metrics, "Frequency [MHz]", frequency)
    # Retarget suggestion (calibration.suggested_frequency_mhz): emitted only
    # when the worst setup WNS leaves the over-provision guard band, so an
    # in-band target reports no metric rather than a redundant number. The QoR
    # diagnosis applies the same formula to its calibrated fraction.
    if setup_wns is not None:
        feature_path = getattr(step.feature, "step", None)
        period_ns = target_period_ns(json_read(feature_path)) if feature_path else None
        if period_ns is not None:
            _add_number_metric(
                metrics,
                "Suggested Frequency [MHz]",
                suggested_frequency_mhz(period_ns, setup_wns, OVER_PROVISION_FRACTION),
            )
    metrics["setup_violation_count"] = setup_violation_count
    metrics["hold_violation_count"] = hold_violation_count
    # Only emit DRV totals when every configured corner succeeded and reported a count:
    # missing corner or counter evidence must stay UNKNOWN, never appear clean.
    drv_counts: dict[str, int] = {}
    if summaries and len(summaries) == len(qor_paths):
        for metric_id, counts in (
            (STA_DRV_METRIC_IDS[0], [s.max_transition_violations for s in summaries]),
            (STA_DRV_METRIC_IDS[1], [s.max_capacitance_violations for s in summaries]),
            (STA_DRV_METRIC_IDS[2], [s.max_fanout_violations for s in summaries]),
        ):
            if all(count is not None for count in counts):
                total = sum(count for count in counts if count is not None)
                drv_counts[metric_id] = total
                metrics[metric_id] = total
    metrics["sta_corner_count"] = len(summaries)
    metrics["sta_expected_corner_count"] = len(qor_paths)
    metrics["sta_missing_corner_count"] = len(qor_paths) - len(summaries)
    metrics["sta_corner_scope"] = "all_configured_corners"
    if setup_corner:
        metrics["sta_worst_setup_corner"] = setup_corner
    if setup_tns_corner:
        metrics["sta_worst_setup_tns_corner"] = setup_tns_corner
    if hold_corner:
        metrics["sta_worst_hold_corner"] = hold_corner
    if hold_tns_corner:
        metrics["sta_worst_hold_tns_corner"] = hold_tns_corner
    if frequency_corner:
        metrics["sta_worst_frequency_corner"] = frequency_corner

    loaded_corners = {summary.corner for summary in summaries}
    expected_corners = [corner for corner, _ in qor_paths]
    signoff_metrics = _sta_signoff_metrics(
        workspace=workspace,
        step=step,
        qor_paths=qor_paths,
        summaries=summaries,
        setup_wns=setup_wns,
        setup_corner=setup_corner,
        setup_tns=setup_tns,
        setup_tns_corner=setup_tns_corner,
        setup_violation_count=setup_violation_count,
        hold_wns=hold_wns,
        hold_corner=hold_corner,
        hold_tns=hold_tns,
        hold_tns_corner=hold_tns_corner,
        hold_violation_count=hold_violation_count,
        frequency=frequency,
        frequency_corner=frequency_corner,
        drv_counts=drv_counts,
    )
    corner_contexts = {
        corner["sta_corner"]: {
            key: value
            for key, value in corner.items()
            if key not in {"availability", "reason", "summary_file"}
        }
        for corner in signoff_metrics["corners"]
    }
    metrics["sta_path_group_metrics"] = _sta_path_group_metrics(summaries, corner_contexts)
    if not save_step_feature_facts(
        step,
        "sta",
        {
            "corner_count": metrics["sta_corner_count"],
            "expected_corner_count": metrics["sta_expected_corner_count"],
            "missing_corner_count": metrics["sta_missing_corner_count"],
            "setup_violation_count": setup_violation_count,
            "hold_violation_count": hold_violation_count,
            **drv_counts,
            "loaded_corners": sorted(loaded_corners),
            "missing_corners": [
                corner for corner in expected_corners if corner not in loaded_corners
            ],
            "signoff_metrics": signoff_metrics,
        },
    ):
        return None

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


def _design_dbu(step: WorkspaceStep) -> float | None:
    """Database units per um recorded in the design summary of *step*."""
    data = feature_data(step, getattr(step.feature, "db", "") or "")
    layout = data.get("Design Layout") if isinstance(data, dict) else None
    dbu = layout.get("design_dbu") if isinstance(layout, dict) else None
    return (
        float(dbu)
        if isinstance(dbu, (int, float))
        and not isinstance(dbu, bool)
        and dbu > 0
        and float(dbu).is_integer()
        else None
    )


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
