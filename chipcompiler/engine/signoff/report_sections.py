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
    EvidenceProvenanceRecord,
    ExecutionMetrics,
    PhysicalMetrics,
    PowerMetrics,
    RoutingMetrics,
    StageExecutionRecord,
    VerificationMetrics,
)
from chipcompiler.engine.signoff.report_extract import (
    StepMetricStore,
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

_CELL_COUNT_STAGES = [
    StepEnum.HARDEN,
    StepEnum.ROUTING,
    StepEnum.CTS,
    StepEnum.PLACEMENT,
    StepEnum.SYNTHESIS,
]

_EXPLICIT_SEQUENTIAL_COUNT_ALIASES = [
    "sequential_cells",
    "seq_cells",
    "sequential_cell_count",
    "flip_flops",
    "registers",
]

_EXPLICIT_COMBINATIONAL_COUNT_ALIASES = [
    "combinational_cells",
    "comb_cells",
    "combinational_cell_count",
]

_CORE_LOGIC_COUNT_ALIASES = ["Instances.logic.num", "logic_cells"]


def _extract_cell_counts(
    q,
    store: StepMetricStore | None,
    provenance: list[EvidenceProvenanceRecord] | None,
) -> tuple[float | None, float | None]:
    """Extract sequential and combinational cell counts without clock-net overlap.

    ``Instances.clock.num`` counts clock-connected instances (CTS buffers/inverters
    and clocked macros), not Liberty-classified sequential cells. Only derive
    combinational cells as ``core_logic - sequential`` from the same physical stage
    when an explicit sequential metric is reported.
    """
    sequential_count, seq_stage, seq_source_key = q(
        "Physical",
        "Sequential Cell Count",
        _CELL_COUNT_STAGES,
        _EXPLICIT_SEQUENTIAL_COUNT_ALIASES,
    )
    combinational_count, _, _ = q(
        "Physical",
        "Combinational Cell Count",
        _CELL_COUNT_STAGES,
        _EXPLICIT_COMBINATIONAL_COUNT_ALIASES,
    )
    if (
        combinational_count is None
        and store is not None
        and sequential_count is not None
        and seq_stage
        and seq_stage != PARAMETERS_STAGE
    ):
        core_logic_count, logic_stage, logic_source_key = store.query(
            "Physical",
            "Combinational Cell Count",
            [seq_stage],
            _CORE_LOGIC_COUNT_ALIASES,
            provenance=None,
        )
        if core_logic_count is not None and 0 <= sequential_count <= core_logic_count:
            combinational_count = core_logic_count - sequential_count
            if provenance is not None:
                provenance.append(
                    EvidenceProvenanceRecord(
                        category="Physical",
                        metric="Combinational Cell Count",
                        value=combinational_count,
                        unit="",
                        status="DERIVED",
                        stage=logic_stage,
                        corner=None,
                        tool=logic_stage,
                        source_metric_id=f"{logic_source_key}-{seq_source_key}",
                        run_id=store.run_id or "run_latest",
                        timestamp=store.timestamp,
                    )
                )
    return sequential_count, combinational_count


def _extract_physical(
    q,
    warnings,
    *,
    store: StepMetricStore | None = None,
    provenance: list[EvidenceProvenanceRecord] | None = None,
) -> PhysicalMetrics:
    def area(name):
        return q(
            "Physical",
            f"{name.title()} Area",
            _AREA_STAGES,
            [
                f"Design Layout.{name}_area",
                f"{name}_area_um2",
                f"{name}_area",
                f"{name}Area",
                f"{name}_area_um",
                f"{name}_area_mm2",
            ],
            "um2",
        )[0]

    def layout_percent(label, key, metric_id):
        return q(
            "Physical",
            label,
            _AREA_STAGES,
            [f"Design Layout.{key}", metric_id, f"{metric_id}_pct"],
            "%",
        )[0]

    die_area_um2 = area("die")
    core_area_um2 = area("core")
    core_utilization_pct = q(
        "Physical",
        "Core Utilization",
        _AREA_STAGES,
        [
            "Design Layout.core_usage",
            "core_utilization",
            "utilization",
            "core_utilization_pct",
            "utilization_pct",
            "coreUtilization",
        ],
        "%",
    )[0]
    if core_utilization_pct is not None and not (0 <= core_utilization_pct <= 100):
        warnings.append(
            DesignReportWarning(
                "PHYS_UTIL_OUT_OF_RANGE",
                f"Core utilization {core_utilization_pct}% is outside standard range (0-100%).",
            )
        )
    sequential_cell_count, combinational_cell_count = _extract_cell_counts(q, store, provenance)
    return PhysicalMetrics(
        die_area_um2=die_area_um2,
        die_area_mm2=round(die_area_um2 / 1e6, 4) if die_area_um2 is not None else None,
        core_area_um2=core_area_um2,
        core_area_mm2=round(core_area_um2 / 1e6, 4) if core_area_um2 is not None else None,
        core_utilization_pct=core_utilization_pct,
        die_utilization_pct=layout_percent("Die Utilization", "die_usage", "die_utilization"),
        effective_std_cell_utilization_pct=layout_percent(
            "Effective Cell Density", "std_cell_utilization", "effective_std_cell_utilization"
        ),
        core_physical_occupancy_pct=layout_percent(
            "Core Physical Occupancy", "core_physical_occupancy", "core_physical_occupancy"
        ),
        die_physical_occupancy_pct=layout_percent(
            "Die Physical Occupancy", "die_physical_occupancy", "die_physical_occupancy"
        ),
        std_cell_area_um2=q(
            "Physical",
            "Standard Cell Area",
            _AREA_STAGES + [StepEnum.SYNTHESIS],
            [
                "Instances.logic.area",
                "Instances.total.area",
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
        combinational_cell_count=combinational_cell_count,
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
