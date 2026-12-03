"""Per-family section extractors for the design-summary report.

Each extractor resolves one metrics family through the shared query helper
(`q`, a thin wrapper around :func:`StepMetricStore.query` plus the
parameters/home fallback), mirroring the GUI extractor's section order.
"""

from chipcompiler.data import StepEnum
from chipcompiler.engine.signoff.report_data import (
    PARAMETERS_STAGE,
    CongestionMetrics,
    DesignReportWarning,
    ExecutionMetrics,
    PhysicalMetrics,
    PowerMetrics,
    RoutingMetrics,
    StageExecutionRecord,
    VerificationMetrics,
)
from chipcompiler.engine.signoff.report_extract import (
    _is_record,
    _parse_number,
    format_duration,
    parse_runtime_seconds,
)
from chipcompiler.utility import JsonObject

_AREA_STAGES = [
    StepEnum.HARDEN,
    StepEnum.ROUTING,
    StepEnum.LEGALIZATION,
    StepEnum.PLACEMENT,
    StepEnum.POST_FLOORPLAN,
]


_INCLUSIVE_LOGIC_COUNT_KEYS = frozenset({"Instances.logic.num", "logic_cells"})


def _normalize_area(value):
    """GUI rule: a die/core area below 100 was reported in mm²."""
    if value is not None and value < 100:
        return value * 1e6
    return value


def _derive_combinational_cell_count(
    raw_value: float | None,
    source_key: str,
    comb_stage: str,
    sequential_cell_count: float | None,
    seq_stage: str,
) -> float | None:
    """Return non-overlapping combinational cell count.

    ``Instances.logic.num`` comes from iDB ``get_num_core_logic()`` (all core
    standard cells excluding macros), while ``Instances.clock.num`` comes from
    ``get_num_clockcell()`` (all clock-connected instances, including CTS cells
    and any clocked macros). Subtracting same-stage ``sequential_cell_count``
    removes double-counting as a fallback until explicit Liberty-classified
    ``combinational_cells`` metrics are emitted.
    """
    if raw_value is None:
        return None
    if (
        source_key in _INCLUSIVE_LOGIC_COUNT_KEYS
        and comb_stage == seq_stage
        and sequential_cell_count is not None
        and 0 <= sequential_cell_count <= raw_value
    ):
        return raw_value - sequential_cell_count
    return raw_value


def _extract_physical(q, warnings) -> PhysicalMetrics:
    die_area_um2 = _normalize_area(
        q(
            "Physical",
            "Die Area",
            _AREA_STAGES,
            [
                "Design Layout.die_area",
                "die_area_um2",
                "die_area",
                "dieArea",
                "die_area_um",
                "die_area_mm2",
            ],
        )[0]
    )
    core_area_um2 = _normalize_area(
        q(
            "Physical",
            "Core Area",
            _AREA_STAGES,
            ["Design Layout.core_area", "core_area_um2", "core_area", "coreArea", "core_area_um"],
        )[0]
    )
    core_utilization_pct = q(
        "Physical",
        "Core Utilization",
        _AREA_STAGES,
        [
            "Design Layout.core_usage",
            "Design Layout.die_usage",
            "core_utilization",
            "utilization",
            "core_utilization_pct",
            "utilization_pct",
            "coreUtilization",
        ],
    )[0]
    if core_utilization_pct is not None and 0 < core_utilization_pct <= 1.0:
        core_utilization_pct = round(core_utilization_pct * 100, 2)
    if core_utilization_pct is not None and not (0 <= core_utilization_pct <= 100):
        warnings.append(
            DesignReportWarning(
                "PHYS_UTIL_OUT_OF_RANGE",
                f"Core utilization {core_utilization_pct}% is outside standard range (0-100%).",
            )
        )
    sequential_cell_count, seq_stage, _ = q(
        "Physical",
        "Sequential Cell Count",
        [
            StepEnum.HARDEN,
            StepEnum.ROUTING,
            StepEnum.CTS,
            StepEnum.PLACEMENT,
            StepEnum.SYNTHESIS,
        ],
        [
            "Instances.clock.num",
            "sequential_cells",
            "seq_cells",
            "sequential_cell_count",
            "flip_flops",
            "registers",
        ],
    )
    comb_raw, comb_stage, comb_source_key = q(
        "Physical",
        "Combinational Cell Count",
        [StepEnum.HARDEN, StepEnum.ROUTING, StepEnum.PLACEMENT, StepEnum.SYNTHESIS],
        [
            "combinational_cells",
            "comb_cells",
            "combinational_cell_count",
            "Instances.logic.num",
            "logic_cells",
        ],
    )
    return PhysicalMetrics(
        die_area_um2=die_area_um2,
        die_area_mm2=round(die_area_um2 / 1e6, 4) if die_area_um2 is not None else None,
        core_area_um2=core_area_um2,
        core_area_mm2=round(core_area_um2 / 1e6, 4) if core_area_um2 is not None else None,
        core_utilization_pct=core_utilization_pct,
        std_cell_area_um2=q(
            "Physical",
            "Standard Cell Area",
            _AREA_STAGES + [StepEnum.SYNTHESIS],
            [
                "Instances.total.area",
                "Instances.logic.area",
                "design.area",
                "stdcell_area",
                "std_cell_area",
                "cell_area",
                "stdCellArea",
                "area",
            ],
        )[0],
        macro_area_um2=q(
            "Physical",
            "Macro Area",
            [StepEnum.HARDEN, StepEnum.ROUTING, StepEnum.PLACEMENT, StepEnum.POST_FLOORPLAN],
            ["Instances.macros.area", "macro_area", "macro_area_um2", "macroArea"],
        )[0],
        macro_count=q(
            "Physical",
            "Macro Count",
            [StepEnum.HARDEN, StepEnum.ROUTING, StepEnum.PLACEMENT, StepEnum.POST_FLOORPLAN],
            ["Instances.macros.num", "macro_count", "num_macros", "macroCount"],
        )[0],
        instance_count=q(
            "Physical",
            "Total Instances",
            [
                StepEnum.HARDEN,
                StepEnum.ROUTING,
                StepEnum.LEGALIZATION,
                StepEnum.PLACEMENT,
                StepEnum.CTS,
                StepEnum.POST_FLOORPLAN,
                StepEnum.SYNTHESIS,
            ],
            [
                "Design Statis.num_instances",
                "Instances.total.num",
                "design.num_cells",
                "instance_count",
                "instances",
                "instanceCount",
                "num_cells",
                "total_instances",
            ],
        )[0],
        sequential_cell_count=sequential_cell_count,
        combinational_cell_count=_derive_combinational_cell_count(
            comb_raw, comb_source_key, comb_stage, sequential_cell_count, seq_stage
        ),
        io_pin_count=q(
            "Physical",
            "IO Pin Count",
            [StepEnum.HARDEN, StepEnum.ROUTING, StepEnum.POST_FLOORPLAN, StepEnum.SYNTHESIS],
            [
                "Design Statis.num_iopins",
                "Instances.total.pin_num",
                "design.num_ports",
                "io_pin_count",
                "io_pins",
                "ioPins",
                "num_ports",
                "pins",
            ],
        )[0],
        net_count=q(
            "Physical",
            "Total Nets",
            [
                StepEnum.HARDEN,
                StepEnum.ROUTING,
                StepEnum.LEGALIZATION,
                StepEnum.PLACEMENT,
                StepEnum.CTS,
                StepEnum.POST_FLOORPLAN,
                StepEnum.SYNTHESIS,
            ],
            [
                "Design Statis.num_nets",
                "design.num_wires",
                "net_count",
                "nets",
                "netCount",
                "num_wires",
            ],
        )[0],
    )


def _extract_routing(q) -> RoutingMetrics:
    routing_completion_pct = q(
        "Routing",
        "Routing Completion",
        [StepEnum.ROUTING, StepEnum.HARDEN, StepEnum.STA],
        [
            "routing_completion",
            "routing_completion_pct",
            "route_completion",
            "route_completion_pct",
            "completion_pct",
            "drc_completion",
            "routed_pct",
            "Nets.routed_pct",
            "routed_nets_pct",
            "route_dr_routed_net_pct",
        ],
    )[0]
    if routing_completion_pct is not None and 0 < routing_completion_pct <= 1.0:
        routing_completion_pct = round(routing_completion_pct * 100, 1)
    return RoutingMetrics(
        hpwl_um=q(
            "Routing",
            "Half-Perimeter Wirelength",
            [StepEnum.PLACEMENT, StepEnum.POST_FLOORPLAN],
            ["place_hpwl", "hpwl", "hpwl_um", "half_perimeter_wirelength"],
        )[0],
        estimated_wirelength_um=q(
            "Routing",
            "Estimated Wirelength",
            [StepEnum.PLACEMENT, StepEnum.CTS, StepEnum.ROUTING],
            [
                "place_flute_wirelength",
                "place_grwl",
                "estimated_wirelength",
                "estimated_wirelength_um",
            ],
        )[0],
        routed_wirelength_um=q(
            "Routing",
            "Routed Wirelength",
            [StepEnum.ROUTING, StepEnum.HARDEN],
            [
                "route_dr_total_wirelength",
                "route_wirelength",
                "Nets.wire_len",
                "routed_wirelength",
                "routed_wirelength_um",
                "wirelength",
                "wire_len",
            ],
        )[0],
        via_count=q(
            "Routing",
            "Via Count",
            [StepEnum.ROUTING, StepEnum.HARDEN],
            [
                "route_dr_total_via_count",
                "route_via_count",
                "Nets.num_via",
                "via_count",
                "vias",
                "num_vias",
                "num_via",
            ],
        )[0],
        routing_completion_pct=routing_completion_pct,
        route_drc_count=q(
            "Routing",
            "Route DRC Violations",
            [StepEnum.ROUTING],
            [
                "route_dr_total_violation_count",
                "route_drc_count",
                "drc_violations",
                "route_violations",
            ],
        )[0],
    )


def _extract_congestion(q) -> CongestionMetrics:
    return CongestionMetrics(
        global_overflow_total=q(
            "Congestion",
            "Global Overflow Total",
            [StepEnum.ROUTING, StepEnum.PLACEMENT],
            [
                "route_la_total_overflow",
                "place_congestion_egr_overflow_total",
                "global_overflow",
                "global_overflow_total",
                "total_overflow",
            ],
        )[0],
        global_overflow_pct=q(
            "Congestion",
            "Global Overflow Pct",
            [StepEnum.ROUTING, StepEnum.PLACEMENT],
            ["global_overflow_pct", "overflow_pct"],
        )[0],
        max_overflow=q(
            "Congestion",
            "Max Overflow",
            [StepEnum.ROUTING, StepEnum.PLACEMENT],
            ["place_congestion_egr_overflow_max", "max_overflow", "peak_overflow"],
        )[0],
        horizontal_congestion_pct=q(
            "Congestion",
            "Horizontal Congestion Pct",
            [StepEnum.PLACEMENT, StepEnum.ROUTING],
            [
                "place_rudy_utilization_max",
                "place_lutrudy_utilization_max",
                "horizontal_congestion_pct",
                "h_congestion_pct",
            ],
        )[0],
        vertical_congestion_pct=q(
            "Congestion",
            "Vertical Congestion Pct",
            [StepEnum.PLACEMENT, StepEnum.ROUTING],
            ["place_rudy_utilization_max", "vertical_congestion_pct", "v_congestion_pct"],
        )[0],
        hotspots_count=q(
            "Congestion",
            "Congestion Hotspots",
            [StepEnum.ROUTING, StepEnum.PLACEMENT],
            ["hotspots_count", "num_hotspots", "hotspot_count"],
        )[0],
    )


def _extract_power(q, params) -> PowerMetrics:
    dynamic_power_mw = q(
        "Power",
        "Dynamic Power",
        [StepEnum.POWER_ANALYSIS, StepEnum.STA, StepEnum.ROUTING, StepEnum.HARDEN],
        [
            "dynamic_power",
            "dynamic_power_mw",
            "power.dynamic",
            "power_dynamic",
            "sta_dynamic_power",
        ],
    )[0]
    leakage_power_mw = q(
        "Power",
        "Leakage Power",
        [StepEnum.POWER_ANALYSIS, StepEnum.STA, StepEnum.ROUTING, StepEnum.HARDEN],
        [
            "leakage_power",
            "leakage_power_mw",
            "power.leakage",
            "power_leakage",
            "sta_leakage_power",
        ],
    )[0]
    total_power_mw = q(
        "Power",
        "Total Power",
        [StepEnum.POWER_ANALYSIS, StepEnum.STA, StepEnum.ROUTING, StepEnum.HARDEN],
        [
            "total_power",
            "total_power_mw",
            "power.total",
            "power_total",
            "power_mw",
            "sta_total_power",
            "power.total_power",
        ],
    )[0]
    if total_power_mw is None and (dynamic_power_mw is not None or leakage_power_mw is not None):
        total_power_mw = round((dynamic_power_mw or 0) + (leakage_power_mw or 0), 3)
    return PowerMetrics(
        total_power_mw=total_power_mw,
        dynamic_power_mw=dynamic_power_mw,
        switching_power_mw=q(
            "Power",
            "Switching Power",
            [StepEnum.POWER_ANALYSIS, StepEnum.STA, StepEnum.ROUTING, StepEnum.HARDEN],
            ["switching_power", "switching_power_mw", "power.switching", "power_switching"],
        )[0],
        internal_power_mw=q(
            "Power",
            "Internal Power",
            [StepEnum.POWER_ANALYSIS, StepEnum.STA, StepEnum.ROUTING, StepEnum.HARDEN],
            ["internal_power", "internal_power_mw", "power.internal", "power_internal"],
        )[0],
        leakage_power_mw=leakage_power_mw,
        voltage_v=q(
            "Power",
            "Operating Voltage",
            [StepEnum.POWER_ANALYSIS, StepEnum.STA, PARAMETERS_STAGE],
            ["voltage", "voltage_v", "VOLTAGE", "VDD", "vdd", "supply_voltage"],
        )[0],
        temperature_c=q(
            "Power",
            "Operating Temperature",
            [StepEnum.POWER_ANALYSIS, StepEnum.STA, PARAMETERS_STAGE],
            ["temperature", "temperature_c", "TEMPERATURE", "TEMP", "temp", "operating_temp"],
        )[0],
        corner=JsonObject(params).get_str("POWER_CORNER", None),
        activity_method=JsonObject(params).get_str("POWER_ACTIVITY", None),
    )


def _extract_verification(q) -> VerificationMetrics:
    drc_count = q(
        "Verification",
        "DRC Violations",
        [StepEnum.DRC, StepEnum.HARDEN, StepEnum.ROUTING],
        ["drc_count", "drc_violations", "violations_count", "errors", "drc_errors"],
    )[0]
    drc_status = "unrun" if drc_count is None else ("clean" if drc_count == 0 else "violations")
    lvs_mismatch_count = q(
        "Verification",
        "LVS Mismatches",
        [StepEnum.LVS, StepEnum.HARDEN],
        ["lvs_count", "lvs_mismatches", "mismatches", "lvs_errors"],
    )[0]
    lvs_status = (
        "unrun"
        if lvs_mismatch_count is None
        else ("matched" if lvs_mismatch_count == 0 else "mismatch")
    )
    return VerificationMetrics(
        drc_count=drc_count,
        drc_status=drc_status,
        lvs_status=lvs_status,
        lvs_mismatch_count=lvs_mismatch_count,
        antenna_violations=q(
            "Verification",
            "Antenna Violations",
            [StepEnum.DRC, StepEnum.ROUTING],
            ["antenna_violations", "antenna_errors", "antenna_count"],
        )[0],
        erc_violations=q(
            "Verification",
            "ERC Violations",
            [StepEnum.DRC, StepEnum.LVS],
            ["erc_violations", "erc_errors", "erc_count"],
        )[0],
        floating_nets_count=q(
            "Verification",
            "Floating Nets",
            [StepEnum.LVS, StepEnum.DRC],
            ["floating_nets", "floating_net_count"],
        )[0],
        unconnected_pins_count=q(
            "Verification",
            "Unconnected Pins",
            [StepEnum.LVS, StepEnum.DRC],
            ["unconnected_pins", "unconnected_pin_count"],
        )[0],
    )


def _extract_execution(flow) -> ExecutionMetrics:
    stages = []
    total_runtime_seconds = 0.0
    peak_memory_mb = None
    for raw_step in JsonObject(flow).get_list("steps"):
        if not _is_record(raw_step):
            continue
        fields = JsonObject(raw_step)
        name = fields.get_str("name", "Unknown")
        tool = fields.get_str("tool", name)
        state = fields.get_str("state", "Unknown")
        runtime_seconds = parse_runtime_seconds(raw_step.get("runtime"))
        info = raw_step.get("info") if _is_record(raw_step.get("info")) else {}
        memory_mb = _parse_number(
            raw_step.get(
                "peak memory (mb)",
                raw_step.get(
                    "peak_memory_mb", raw_step.get("peakMemoryMb", info.get("peak memory (mb)"))
                ),
            )
        )
        if runtime_seconds is not None:
            total_runtime_seconds += runtime_seconds
        if memory_mb is not None and (peak_memory_mb is None or memory_mb > peak_memory_mb):
            peak_memory_mb = memory_mb
        stages.append(
            StageExecutionRecord(
                stage=name,
                tool=tool,
                runtime_seconds=runtime_seconds,
                runtime_formatted=format_duration(runtime_seconds),
                peak_memory_mb=memory_mb,
                state=state,
            )
        )
    return ExecutionMetrics(
        total_runtime_seconds=total_runtime_seconds if total_runtime_seconds > 0 else None,
        total_runtime_formatted=format_duration(total_runtime_seconds),
        peak_memory_mb=peak_memory_mb,
        stages=stages,
    )
