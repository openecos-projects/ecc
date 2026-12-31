"""Timing-chain extraction for the design-summary report.

Corner assembly, top-level slack rollup, target resolution, and the
timing/clock families. Kept together because the top-level slacks roll up
from the multi-corner records and the derived fmax / critical-path rules
depend on that rollup.
"""

from chipcompiler.analysis.qor.calibration import (
    OVER_PROVISION_FRACTION,
)
from chipcompiler.analysis.qor.calibration import (
    suggested_frequency_mhz as _suggest_frequency_mhz,
)
from chipcompiler.data.types import StepEnum
from chipcompiler.engine.signoff.inputs import (
    _is_record,
    _parse_corner_attributes,
    _parse_number,
)
from chipcompiler.engine.signoff.report_data import (
    PARAMETERS_STAGE,
    ClockMetrics,
    CornerTimingRecord,
    TimingMetrics,
)
from chipcompiler.utility import JsonObject


def _extract_corner_records(store, inputs) -> list[CornerTimingRecord]:
    """Merge STA corner payloads from stage stores and corner reports."""
    merged_corners: dict[str, dict] = {}
    corner_sources = []
    for stage_name in (StepEnum.STA, StepEnum.SYNTHESIS):
        stage_data = store.stage(stage_name)
        corners = stage_data.get("corners") if _is_record(stage_data) else None
        if _is_record(corners):
            corner_sources.append(corners)
    if _is_record(inputs.get("sta_corner_reports")):
        corner_sources.append(inputs["sta_corner_reports"])
    for source in corner_sources:
        for corner_name, corner_data in source.items():
            if _is_record(corner_data):
                merged_corners.setdefault(corner_name, {}).update(corner_data)

    records = []
    for corner_name, corner_data in merged_corners.items():
        process, temperature, voltage, rc_corner = _parse_corner_attributes(corner_name)
        corner_fields = JsonObject(corner_data)
        setup_obj = corner_fields.get_obj("setup")
        hold_obj = corner_fields.get_obj("hold")
        summary_obj = corner_fields.get_obj("summary")
        summary_setup = summary_obj.get_obj("setup")
        summary_hold = summary_obj.get_obj("hold")

        def pick(*candidates):
            for candidate in candidates:
                number = _parse_number(candidate)
                if number is not None:
                    return number
            return None

        corner_setup_wns = pick(
            corner_data.get("setup_wns"),
            corner_data.get("wns"),
            setup_obj.get("wns"),
            summary_setup.get("wns"),
        )
        corner_hold_wns = pick(
            corner_data.get("hold_wns"), hold_obj.get("wns"), summary_hold.get("wns")
        )
        # Missing evidence is never a pass: a corner only passes when a
        # measured slack exists and is non-negative; with no slack at all
        # the corner stays unknown.
        measured = [s for s in (corner_setup_wns, corner_hold_wns) if s is not None]
        if any(s < 0 for s in measured):
            corner_status = "fail"
        elif measured:
            corner_status = "pass"
        else:
            corner_status = "unknown"
        records.append(
            CornerTimingRecord(
                corner=corner_name,
                process_corner=corner_fields.get_str("process", process),
                voltage_v=pick(corner_data.get("voltage"), corner_data.get("voltage_v"), voltage),
                temperature_c=pick(
                    corner_data.get("temperature"), corner_data.get("temperature_c"), temperature
                ),
                rc_corner=corner_fields.get_str("rc", rc_corner),
                setup_wns_ns=corner_setup_wns,
                setup_tns_ns=pick(
                    corner_data.get("setup_tns"),
                    corner_data.get("tns"),
                    setup_obj.get("tns"),
                    summary_setup.get("tns"),
                ),
                hold_wns_ns=corner_hold_wns,
                hold_tns_ns=pick(
                    corner_data.get("hold_tns"), hold_obj.get("tns"), summary_hold.get("tns")
                ),
                violating_endpoints_setup=pick(
                    corner_data.get("violating_endpoints_setup"),
                    setup_obj.get("nvp"),
                    summary_setup.get("nvp"),
                ),
                violating_endpoints_hold=pick(
                    corner_data.get("violating_endpoints_hold"),
                    hold_obj.get("nvp"),
                    summary_hold.get("nvp"),
                ),
                status=corner_status,
            )
        )
    return records


def _rollup_from_corners(corners, values: dict) -> None:
    """Fill missing top-level timing slack from the multi-corner records."""
    if not corners:
        return
    for key, attr in (
        ("setup_wns_ns", "setup_wns_ns"),
        ("setup_tns_ns", "setup_tns_ns"),
        ("hold_wns_ns", "hold_wns_ns"),
        ("hold_tns_ns", "hold_tns_ns"),
    ):
        if values.get(key) is None:
            valid = [
                getattr(corner, attr) for corner in corners if getattr(corner, attr) is not None
            ]
            values[key] = min(valid) if valid else None
    if values.get("violating_endpoints_setup") is None:
        # Aggregate only measured counts: summing absent values as zero
        # would present missing timing evidence as zero violations.
        measured_setup = [
            corner.violating_endpoints_setup
            for corner in corners
            if corner.violating_endpoints_setup is not None
        ]
        values["violating_endpoints_setup"] = float(sum(measured_setup)) if measured_setup else None
    if values.get("violating_endpoints_hold") is None:
        measured_hold = [
            corner.violating_endpoints_hold
            for corner in corners
            if corner.violating_endpoints_hold is not None
        ]
        values["violating_endpoints_hold"] = float(sum(measured_hold)) if measured_hold else None


def _timing_targets(q, inputs):
    """Resolve the target clock period / frequency pair."""
    period_value = q(
        "Timing",
        "Target Clock Period",
        [
            StepEnum.STA,
            StepEnum.CTS,
            StepEnum.ROUTING,
            StepEnum.PLACEMENT,
            StepEnum.SYNTHESIS,
            PARAMETERS_STAGE,
        ],
        [
            "clock_period",
            "CLOCK_PERIOD",
            "target_clock_period",
            "target_clock_period_ns",
            "clockPeriod",
            "target_period",
            "PERIOD",
            "period",
            "SDC_CLOCK_PERIOD",
            "sdc_clock_period",
            "summary.clock_period",
            "summary.setup.clock_period",
            "summary.target_clock_period",
        ],
    )[0]
    if period_value is not None and period_value > 0:
        return period_value, round(1000 / period_value, 2)
    freq_value = q(
        "Timing",
        "Target Frequency",
        [StepEnum.STA, PARAMETERS_STAGE, StepEnum.SYNTHESIS],
        [
            "Frequency max [MHz]",
            "Frequency max",
            "Frequency [MHz]",
            "Frequency",
            "frequency_max_mhz",
            "frequency_max",
            "CLOCK_FREQ_MHZ",
            "target_frequency_mhz",
            "clock_frequency_mhz",
            "target_frequency",
            "frequencyTarget",
            "FREQUENCY",
            "frequency",
        ],
    )[0]
    frequency_target = inputs.get("frequency_target")
    if freq_value is not None and freq_value > 0:
        return round(1000 / freq_value, 3), freq_value
    if isinstance(frequency_target, (int, float)) and frequency_target > 0:
        return round(1000 / frequency_target, 3), float(frequency_target)
    return None, None


def _sta_frequency_unavailable(inputs: dict) -> bool:
    """Distinguish explicit STA unavailability from legacy reports with no Fmax field."""
    corner_sources = [JsonObject(inputs.get("sta_corner_reports"))]
    for source in ("step_metrics", "step_summaries"):
        stage = JsonObject(inputs.get(source)).get_obj(StepEnum.STA)
        # Workspace feature files wrap the STA facts under a second "sta" key.
        for facts in (stage, stage.get_obj("sta")):
            frequency = facts.get_obj("signoff_metrics").get_obj("frequency")
            if frequency.get("status") == "unavailable":
                return True
        corner_sources.append(stage.get_obj("corners"))

    saw_null = False
    for corners in corner_sources:
        for name, payload in corners.items():
            if name == "POST_SYNTHESIS":
                continue
            corner = JsonObject(payload)
            # JSON summaries nest setup metrics, while parsed text reports use flat keys.
            for fields in (corner.get_obj("summary").get_obj("setup"), corner):
                if "frequency_mhz" in fields and fields["frequency_mhz"] is None:
                    saw_null = True
                if (fields.get_number("frequency_mhz") or 0) > 0:
                    return False
    return saw_null


def _extract_timing(q, inputs, corners) -> TimingMetrics:
    target_clock_period_ns, target_frequency_mhz = _timing_targets(q, inputs)

    values = {
        "setup_wns_ns": q(
            "Timing",
            "Setup WNS",
            [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS, StepEnum.PLACEMENT, StepEnum.SYNTHESIS],
            [
                "sta_setup_wns",
                "setup_wns",
                "setup.wns",
                "summary.setup.wns",
                "summary.wns",
                "worst_negative_slack_setup",
                "worst_negative_slack",
                "worstSetup.wns",
                "wns",
            ],
        )[0],
        "setup_tns_ns": q(
            "Timing",
            "Setup TNS",
            [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS, StepEnum.PLACEMENT, StepEnum.SYNTHESIS],
            [
                "sta_setup_tns",
                "setup_tns",
                "setup.tns",
                "summary.setup.tns",
                "summary.tns",
                "total_negative_slack_setup",
                "total_negative_slack",
                "tns",
            ],
        )[0],
        "hold_wns_ns": q(
            "Timing",
            "Hold WNS",
            [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS, StepEnum.PLACEMENT],
            [
                "sta_hold_wns",
                "hold_wns",
                "hold.wns",
                "summary.hold.wns",
                "hold_worst_negative_slack",
                "worstHold.wns",
            ],
        )[0],
        "hold_tns_ns": q(
            "Timing",
            "Hold TNS",
            [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS, StepEnum.PLACEMENT],
            [
                "sta_hold_tns",
                "hold_tns",
                "hold.tns",
                "summary.hold.tns",
                "hold_total_negative_slack",
            ],
        )[0],
        "violating_endpoints_setup": q(
            "Timing",
            "Setup Violating Endpoints",
            [StepEnum.STA, StepEnum.ROUTING],
            [
                "violating_endpoints_setup",
                "setup.nvp",
                "summary.setup.nvp",
                "setup_violating_endpoints",
                "setup_nvp",
                "setupViolationCount",
                "nvp",
            ],
        )[0],
        "violating_endpoints_hold": q(
            "Timing",
            "Hold Violating Endpoints",
            [StepEnum.STA, StepEnum.ROUTING],
            [
                "violating_endpoints_hold",
                "hold.nvp",
                "summary.hold.nvp",
                "hold_violating_endpoints",
                "hold_nvp",
                "holdViolationCount",
            ],
        )[0],
    }
    _rollup_from_corners(corners, values)
    setup_wns_ns = values["setup_wns_ns"]

    sta_fmax_unavailable = _sta_frequency_unavailable(inputs)
    fmax_mhz = None
    if not sta_fmax_unavailable:
        fmax_mhz = q(
            "Timing",
            "Achieved Fmax",
            [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS],
            [
                "sta_frequency_mhz",
                "frequency_mhz",
                "fmax",
                "achieved_frequency",
                "summary.setup.frequency_mhz",
                "setup.frequency_mhz",
                "summary.frequency_mhz",
            ],
        )[0]
        if fmax_mhz is None and target_clock_period_ns is not None:
            min_period = target_clock_period_ns - (setup_wns_ns or 0)
            if min_period > 0:
                fmax_mhz = round(1000 / min_period, 2)

    # Retarget suggestion: the same over-provision guard band as the
    # sta_suggested_frequency_mhz metric (calibration.suggested_frequency_mhz).
    # Inside the band there is nothing to suggest, so both fields stay None.
    suggestion_mhz = (
        _suggest_frequency_mhz(target_clock_period_ns, setup_wns_ns, OVER_PROVISION_FRACTION)
        if target_clock_period_ns is not None and setup_wns_ns is not None
        else None
    )
    suggested_frequency_mhz = round(suggestion_mhz, 2) if suggestion_mhz else None
    suggested_period_ns = round(1000 / suggestion_mhz, 3) if suggestion_mhz else None

    slew_violations = q(
        "Timing",
        "Max Slew Violations",
        [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS, StepEnum.SYNTHESIS],
        [
            "slew_violations",
            "max_slew_violations",
            "slew_viols",
            "trans_violations",
            "transition_violations",
            "max_transition_violations",
            "slew_violation_count",
            "summary.slew.violations",
            "slew.violations",
            "check_slew",
        ],
    )[0]
    cap_violations = q(
        "Timing",
        "Max Cap Violations",
        [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS, StepEnum.SYNTHESIS],
        [
            "cap_violations",
            "max_cap_violations",
            "cap_viols",
            "capacitance_violations",
            "max_capacitance_violations",
            "cap_violation_count",
            "summary.cap.violations",
            "cap.violations",
            "check_cap",
        ],
    )[0]
    fanout_violations = q(
        "Timing",
        "Max Fanout Violations",
        [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS, StepEnum.SYNTHESIS],
        [
            "fanout_violations",
            "max_fanout_violations",
            "fanout_viols",
            "fanout_violation_count",
            "summary.fanout.violations",
            "fanout.violations",
            "check_fanout",
        ],
    )[0]
    # A met setup slack does not prove the DRC limits were checked: leave
    # unmeasured violation counts unknown instead of inventing zeros.

    critical_path_delay_ns = q(
        "Timing",
        "Critical Path Delay",
        [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS, StepEnum.SYNTHESIS],
        [
            "critical_path_delay",
            "critical_path_delay_ns",
            "crit_path_delay",
            "data_path_delay",
            "arrival_time",
            "data_arrival_time",
            "path_delay",
            "worst_path_delay",
        ],
    )[0]
    if critical_path_delay_ns is None:
        if target_clock_period_ns is not None and setup_wns_ns is not None:
            derived = target_clock_period_ns - setup_wns_ns
            if derived > 0:
                critical_path_delay_ns = round(derived, 3)
        elif fmax_mhz is not None and fmax_mhz > 0:
            critical_path_delay_ns = round(1000 / fmax_mhz, 3)

    return TimingMetrics(
        target_clock_period_ns=target_clock_period_ns,
        target_frequency_mhz=target_frequency_mhz,
        fmax_mhz=fmax_mhz,
        suggested_frequency_mhz=suggested_frequency_mhz,
        suggested_period_ns=suggested_period_ns,
        slew_violations=slew_violations,
        cap_violations=cap_violations,
        fanout_violations=fanout_violations,
        critical_path_delay_ns=critical_path_delay_ns,
        **values,
    )


def _extract_clock(q) -> ClockMetrics:
    # q() returns (value, stage, source_key): the source key decides the
    # unit heuristic, so unpack it into skew_key explicitly.
    skew_value, _stage, skew_key = q(
        "Clock",
        "Clock Skew",
        [StepEnum.CTS, StepEnum.STA, StepEnum.ROUTING],
        [
            "cts_worst_optimized_skew_ns",
            "worst_optimized_skew_ns",
            "cts_worst_skew_ns",
            "worst_skew_ns",
            "clock_skew",
            "skew_ps",
            "skew",
            "max_clock_skew",
            "cts_clock_skew",
            "worst_skew",
        ],
    )
    clock_skew_ps = None
    if skew_value is not None:
        if skew_key.endswith("_ns") or (0 < skew_value < 10.0):
            clock_skew_ps = round(skew_value * 1000, 1)
        else:
            clock_skew_ps = round(skew_value, 1)

    clock_buffer_count = q(
        "Clock",
        "Clock Buffer Count",
        [StepEnum.CTS, StepEnum.ROUTING, StepEnum.PLACEMENT, StepEnum.POST_FLOORPLAN],
        [
            "cts_buffer_count",
            "CTS.buffer_num",
            "buffer_num",
            "clock_buffer_count",
            "clock_buffers",
            "num_clock_buffers",
        ],
    )[0]
    clock_inverter_count = q(
        "Clock",
        "Clock Inverter Count",
        [StepEnum.CTS, StepEnum.ROUTING],
        ["cts_inverter_count", "clock_inverter_count", "clock_inverters", "num_clock_inverters"],
    )[0]
    clock_cell_count = q(
        "Clock",
        "Clock Cell Count",
        [StepEnum.CTS, StepEnum.ROUTING, StepEnum.HARDEN],
        ["Instances.clock.num", "clock_cell_count", "clock_cells"],
    )[0]
    if clock_cell_count is not None:
        clock_total_buffers = clock_cell_count
    elif clock_buffer_count is not None or clock_inverter_count is not None:
        clock_total_buffers = (clock_buffer_count or 0) + (clock_inverter_count or 0)
    else:
        clock_total_buffers = None

    return ClockMetrics(
        clock_skew_ps=clock_skew_ps,
        clock_latency_ns=q(
            "Clock",
            "Clock Insertion Latency",
            [StepEnum.CTS, StepEnum.STA, StepEnum.ROUTING],
            [
                "cts_worst_max_insertion_latency_ns",
                "worst_max_insertion_latency_ns",
                "cts_insertion_latency_ns",
                "worst_insertion_latency_ns",
                "clock_latency",
                "latency_ns",
                "insertion_latency",
                "clock_insertion_delay",
                "cts_latency",
                "insertion_delay",
            ],
        )[0],
        clock_wirelength_um=q(
            "Clock",
            "Clock Wirelength",
            [StepEnum.CTS, StepEnum.ROUTING],
            [
                "total_clock_wirelength",
                "CTS.total_clock_wirelength",
                "clock_wirelength",
                "clock_wire_length",
                "clock_wirelength_um",
            ],
        )[0],
        clock_max_wirelength_um=q(
            "Clock",
            "Max Clock Wirelength",
            [StepEnum.CTS, StepEnum.ROUTING],
            ["cts_clock_wirelength_max", "max_clock_wirelength", "CTS.max_clock_wirelength"],
        )[0],
        clock_buffer_count=clock_buffer_count,
        clock_inverter_count=clock_inverter_count,
        clock_total_buffers=clock_total_buffers,
        clock_buffer_area_um2=q(
            "Clock",
            "Clock Buffer Area",
            [StepEnum.CTS, StepEnum.ROUTING],
            ["cts_buffer_area", "CTS.buffer_area", "buffer_area", "clock_buffer_area"],
        )[0],
        clock_path_max_buffer=q(
            "Clock",
            "Clock Path Max Buffer",
            [StepEnum.CTS],
            ["clock_path_max_buffer", "CTS.clock_path_max_buffer", "max_buffer_per_path"],
        )[0],
        clock_path_min_buffer=q(
            "Clock",
            "Clock Path Min Buffer",
            [StepEnum.CTS],
            ["clock_path_min_buffer", "CTS.clock_path_min_buffer", "min_buffer_per_path"],
        )[0],
        clock_nets_count=q(
            "Clock",
            "Clock Nets Count",
            [StepEnum.CTS, StepEnum.ROUTING, StepEnum.HARDEN],
            ["Nets.num_clock", "num_clock_nets", "clock_nets", "num_clock"],
        )[0],
        clock_tree_levels=q(
            "Clock",
            "Clock Tree Levels",
            [StepEnum.CTS, StepEnum.STA],
            [
                "cts_clock_tree_max_level",
                "CTS.max_level_of_clock_tree",
                "max_level_of_clock_tree",
                "clock_tree_max_level",
                "clock_tree_levels",
                "clock_levels",
                "tree_depth",
                "max_level",
                "clock_max_level",
            ],
        )[0],
        clock_cell_count=clock_cell_count,
    )
