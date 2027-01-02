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
from chipcompiler.engine.signoff.frequency import (
    corner_setup_wns,
    resolve_sta_frequencies,
    stage_rejected_corners,
)
from chipcompiler.engine.signoff.inputs import (
    _is_record,
    _parse_corner_attributes,
    _parse_number,
    is_postsyn_corner,
)
from chipcompiler.engine.signoff.report_data import (
    PARAMETERS_STAGE,
    ClockMetrics,
    CornerTimingRecord,
    EvidenceProvenanceRecord,
    TimingMetrics,
)
from chipcompiler.utility import JsonObject


def _build_corner_record(
    corner_name: str, corner_data: dict, rejected: frozenset[str]
) -> CornerTimingRecord | None:
    process, temperature, voltage, rc_corner = _parse_corner_attributes(corner_name)
    corner_fields = JsonObject(corner_data)
    setup_obj, hold_obj = corner_fields.get_obj("setup"), corner_fields.get_obj("hold")
    summary_obj = corner_fields.get_obj("summary")
    summary_setup, summary_hold = summary_obj.get_obj("setup"), summary_obj.get_obj("hold")
    saw_rejected = False
    accepted_owners: list[str] = []
    c_top = (corner_data,)

    def _pick(ckey: str | None, *entries: tuple[object, tuple[dict | JsonObject, ...]]):
        nonlocal saw_rejected
        for candidate, owners in entries:
            if candidate is None:
                continue
            owner = corner_name
            if rejected:
                chain = (candidate, *owners) if isinstance(candidate, dict) else owners
                for rec in chain:
                    for key in (ckey, "corner") if ckey else ("corner",):
                        if isinstance(val := rec.get(key), str) and val:
                            owner = val
                            break
                    else:
                        continue
                    break
                if owner in rejected:
                    saw_rejected = True
                    continue
            if (number := _parse_number(candidate)) is not None:
                if ckey is not None and owner not in accepted_owners:
                    accepted_owners.append(owner)
                return number
        return None

    def _mode(ckey: str, top_keys: tuple[str, ...], sub_key: str, sub, sum_sub):
        return _pick(
            ckey,
            *((corner_data.get(k), c_top) for k in top_keys),
            (sub.get(sub_key), (sub, corner_data)),
            (sum_sub.get(sub_key), (sum_sub, summary_obj, corner_data)),
        )

    setup_wns = _mode(
        "sta_worst_setup_corner", ("setup_wns", "wns"), "wns", setup_obj, summary_setup
    )
    hold_wns = _mode("sta_worst_hold_corner", ("hold_wns",), "wns", hold_obj, summary_hold)
    setup_tns = _mode(
        "sta_worst_setup_tns_corner", ("setup_tns", "tns"), "tns", setup_obj, summary_setup
    )
    hold_tns = _mode("sta_worst_hold_tns_corner", ("hold_tns",), "tns", hold_obj, summary_hold)
    setup_nvp = _mode(
        "sta_corner_scope", ("violating_endpoints_setup",), "nvp", setup_obj, summary_setup
    )
    hold_nvp = _mode(
        "sta_corner_scope", ("violating_endpoints_hold",), "nvp", hold_obj, summary_hold
    )
    if (saw_rejected or corner_name in rejected) and all(
        v is None for v in (setup_wns, hold_wns, setup_tns, hold_tns, setup_nvp, hold_nvp)
    ):
        return None
    measured = [s for s in (setup_wns, hold_wns) if s is not None]
    status = "fail" if any(s < 0 for s in measured) else ("pass" if measured else "unknown")
    display = accepted_owners[0] if corner_name in rejected and accepted_owners else corner_name

    def _attr(*vals):
        return _pick(None, *((v, c_top) for v in vals))

    return CornerTimingRecord(
        corner=display,
        process_corner=corner_fields.get_str("process", process),
        voltage_v=_attr(corner_data.get("voltage"), corner_data.get("voltage_v"), voltage),
        temperature_c=_attr(
            corner_data.get("temperature"), corner_data.get("temperature_c"), temperature
        ),
        rc_corner=corner_fields.get_str("rc", rc_corner),
        setup_wns_ns=setup_wns,
        setup_tns_ns=setup_tns,
        hold_wns_ns=hold_wns,
        hold_tns_ns=hold_tns,
        violating_endpoints_setup=setup_nvp,
        violating_endpoints_hold=hold_nvp,
        status=status,
    )


def _extract_corner_records(
    store, inputs, *, rejected: frozenset[str] = frozenset()
) -> list[CornerTimingRecord]:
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
    return [
        rec
        for name, data in merged_corners.items()
        if (rec := _build_corner_record(name, data, rejected)) is not None
    ]


def _rollup_from_corners(corners, values: dict, *, has_rejected: bool = False) -> None:
    """Fill missing top-level timing slack from eligible multi-corner records."""
    if not corners:
        return
    for key, attr in (
        ("setup_wns_ns", "setup_wns_ns"),
        ("setup_tns_ns", "setup_tns_ns"),
        ("hold_wns_ns", "hold_wns_ns"),
        ("hold_tns_ns", "hold_tns_ns"),
    ):
        if values.get(key) is None:
            pool = (
                [c for c in corners if not has_rejected and is_postsyn_corner(c.corner)]
                if key == "setup_wns_ns"
                else corners
            )
            valid = [getattr(corner, attr) for corner in pool if getattr(corner, attr) is not None]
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


def _timing_targets(q, inputs, *, store=None, provenance=None):
    """Resolve the target clock period / frequency pair."""
    sta_rejected = stage_rejected_corners(inputs, store, StepEnum.STA) if store else frozenset()

    def _target(metric: str, stages: list, aliases: list[str]) -> float | None:
        if store is None:
            return q(
                "Timing",
                metric,
                stages,
                aliases,
                exclude_postsyn=True,
                corner_keys=("sta_worst_frequency_corner", "corner"),
            )[0]
        for stage in stages:
            if stage == PARAMETERS_STAGE:
                val = q(
                    "Timing",
                    metric,
                    [PARAMETERS_STAGE],
                    aliases,
                    exclude_postsyn=True,
                    corner_keys=("sta_worst_frequency_corner", "corner"),
                )[0]
            else:
                val = store.query(
                    "Timing",
                    metric,
                    [stage],
                    aliases,
                    "",
                    provenance,
                    exclude_postsyn=True,
                    corner_keys=("sta_worst_frequency_corner", "corner"),
                    excluded_corners=stage_rejected_corners(inputs, store, stage, sta_rejected),
                )[0]
            if val is not None:
                return val
        return None

    period_value = _target(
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
    )
    if period_value is not None and period_value > 0:
        return period_value, round(1000 / period_value, 2)
    target_freq_aliases = [
        "Frequency max [MHz]",
        "Frequency max",
        "frequency_max_mhz",
        "frequency_max",
        "CLOCK_FREQ_MHZ",
        "sta_target_frequency_mhz",
        "target_frequency_mhz",
        "clock_frequency_mhz",
        "target_frequency",
        "frequencyTarget",
    ]
    freq_value = _target(
        "Target Frequency",
        [StepEnum.STA, PARAMETERS_STAGE, StepEnum.SYNTHESIS],
        target_freq_aliases,
    )
    if freq_value is None:
        freq_value = _target(
            "Target Frequency",
            [PARAMETERS_STAGE, StepEnum.SYNTHESIS],
            ["Frequency [MHz]", "Frequency", "FREQUENCY", "frequency"],
        )
    frequency_target = inputs.get("frequency_target")
    if freq_value is not None and freq_value > 0:
        return round(1000 / freq_value, 3), freq_value
    if isinstance(frequency_target, (int, float)) and frequency_target > 0:
        return round(1000 / frequency_target, 3), float(frequency_target)
    return None, None


_SETUP_WNS_ALIASES = (
    "sta_setup_wns",
    "setup_wns",
    "setup.wns",
    "summary.setup.wns",
    "summary.wns",
    "worst_negative_slack_setup",
    "worst_negative_slack",
    "worstSetup.wns",
    "wns",
)


def _validated_setup_wns(inputs, store, provenance, sta_rejected: frozenset[str]) -> float | None:
    """Resolve signoff/PnR setup WNS: STA stage -> STA corners -> earlier PnR stages."""

    def _query_stage(stage_name: StepEnum) -> float | None:
        if store is None:
            return None
        stage_excl = (
            sta_rejected
            if stage_name == StepEnum.STA
            else stage_rejected_corners(inputs, store, stage_name, sta_rejected)
        )
        return store.query(
            "Timing",
            "Setup WNS",
            [stage_name],
            list(_SETUP_WNS_ALIASES),
            "ns",
            provenance,
            exclude_postsyn=True,
            corner_keys=("sta_worst_setup_corner", "corner"),
            skip_subkeys=frozenset({"hold"}),
            excluded_corners=stage_excl,
        )[0]

    if (sta_wns := _query_stage(StepEnum.STA)) is not None:
        return sta_wns
    if (hit := corner_setup_wns(inputs, store, sta_rejected)) is not None:
        val, corner, src = hit
        if provenance is not None:
            provenance.append(
                EvidenceProvenanceRecord(
                    "Timing",
                    "Setup WNS",
                    val,
                    "ns",
                    "VERIFIED",
                    StepEnum.STA,
                    corner,
                    StepEnum.STA,
                    src,
                    getattr(store, "run_id", None) or "run_latest",
                    getattr(store, "timestamp", ""),
                )
            )
        return val
    for stage_name in (StepEnum.ROUTING, StepEnum.CTS, StepEnum.PLACEMENT):
        if (stage_wns := _query_stage(stage_name)) is not None:
            return stage_wns
    return None


def _extract_timing(
    q,
    inputs,
    corners,
    *,
    store=None,
    provenance=None,
    sta_rejected: frozenset[str] | None = None,
) -> TimingMetrics:
    if sta_rejected is None:
        sta_rejected = (
            stage_rejected_corners(inputs, store, StepEnum.STA)
            if store is not None
            else frozenset()
        )
    target_clock_period_ns, target_frequency_mhz = _timing_targets(
        q, inputs, store=store, provenance=provenance
    )
    derived_setup_wns_ns = _validated_setup_wns(inputs, store, provenance, sta_rejected)
    frequencies = resolve_sta_frequencies(
        inputs,
        store=store,
        provenance=provenance,
        target_clock_period_ns=target_clock_period_ns,
        setup_wns_ns=derived_setup_wns_ns,
    )
    setup_wns_ns = (
        derived_setup_wns_ns
        if derived_setup_wns_ns is not None
        else (
            None
            if sta_rejected
            else q("Timing", "Setup WNS", [StepEnum.SYNTHESIS], list(_SETUP_WNS_ALIASES))[0]
        )
    )

    def _query_timing(
        attr: str,
        metric: str,
        stages: list[StepEnum],
        aliases: list[str],
        *,
        corner_keys: tuple[str, ...] = ("corner",),
        skip_subkeys: frozenset[str] = frozenset(),
    ) -> float | None:
        if store is None:
            return q("Timing", metric, stages, aliases)[0]
        has_corner = any(getattr(c, attr) is not None for c in corners)
        for stage_name in stages:
            if stage_name == StepEnum.SYNTHESIS and sta_rejected:
                continue
            stage_excl = (
                sta_rejected
                if stage_name == StepEnum.STA
                else stage_rejected_corners(inputs, store, stage_name, sta_rejected)
            )
            val = store.query(
                "Timing",
                metric,
                [stage_name],
                aliases,
                "",
                provenance,
                corner_keys=corner_keys,
                skip_subkeys=skip_subkeys,
                excluded_corners=stage_excl,
            )[0]
            if val is not None:
                return val
            if stage_name == StepEnum.STA and has_corner:
                return None
        return None

    _setup_tns_keys = ("sta_worst_setup_tns_corner", "corner")
    _hold_wns_keys = ("sta_worst_hold_corner", "corner")
    _hold_tns_keys = ("sta_worst_hold_tns_corner", "corner")
    _scope_keys = ("sta_corner_scope", "corner")
    _all_stages = [
        StepEnum.STA,
        StepEnum.ROUTING,
        StepEnum.CTS,
        StepEnum.PLACEMENT,
        StepEnum.SYNTHESIS,
    ]
    _pnr_stages, _end_stages = _all_stages[:-1], [StepEnum.STA, StepEnum.ROUTING]
    _skip_hold, _skip_setup = frozenset({"hold"}), frozenset({"setup"})
    _specs = (
        (
            "setup_tns_ns",
            "Setup TNS",
            _all_stages,
            "sta_setup_tns setup_tns setup.tns summary.setup.tns summary.tns "
            "total_negative_slack_setup total_negative_slack tns",
            _setup_tns_keys,
            _skip_hold,
        ),
        (
            "hold_wns_ns",
            "Hold WNS",
            _pnr_stages,
            "sta_hold_wns hold_wns hold.wns summary.hold.wns hold_worst_negative_slack "
            "worstHold.wns",
            _hold_wns_keys,
            _skip_setup,
        ),
        (
            "hold_tns_ns",
            "Hold TNS",
            _pnr_stages,
            "sta_hold_tns hold_tns hold.tns summary.hold.tns hold_total_negative_slack",
            _hold_tns_keys,
            _skip_setup,
        ),
        (
            "violating_endpoints_setup",
            "Setup Violating Endpoints",
            _end_stages,
            "violating_endpoints_setup setup.nvp summary.setup.nvp setup_violating_endpoints "
            "setup_nvp setupViolationCount nvp",
            _scope_keys,
            _skip_hold,
        ),
        (
            "violating_endpoints_hold",
            "Hold Violating Endpoints",
            _end_stages,
            "violating_endpoints_hold hold.nvp summary.hold.nvp hold_violating_endpoints "
            "hold_nvp holdViolationCount",
            _scope_keys,
            _skip_setup,
        ),
    )
    values = {"setup_wns_ns": setup_wns_ns}
    for attr, metric, stages, alias_str, ckeys, skip in _specs:
        values[attr] = _query_timing(
            attr, metric, stages, alias_str.split(), corner_keys=ckeys, skip_subkeys=skip
        )
    _rollup_from_corners(corners, values, has_rejected=bool(sta_rejected))

    fmax_mhz = frequencies.fmax_mhz
    reg2reg_fmax_mhz = frequencies.reg2reg_fmax_mhz
    sta_fmax_unavailable = frequencies.sta_fmax_unavailable

    # Retarget suggestion: the same over-provision guard band as the
    # sta_suggested_frequency_mhz metric (calibration.suggested_frequency_mhz).
    # Inside the band there is nothing to suggest, so both fields stay None.
    suggestion_mhz = (
        _suggest_frequency_mhz(
            target_clock_period_ns, derived_setup_wns_ns, OVER_PROVISION_FRACTION
        )
        if target_clock_period_ns is not None and derived_setup_wns_ns is not None
        else None
    )
    suggested_frequency_mhz = round(suggestion_mhz, 2) if suggestion_mhz else None
    suggested_period_ns = round(1000 / suggestion_mhz, 3) if suggestion_mhz else None

    _drv_stages = [StepEnum.STA, StepEnum.ROUTING, StepEnum.CTS, StepEnum.SYNTHESIS]
    _drv_specs = (
        (
            "Max Slew Violations",
            "slew_violations max_slew_violations slew_viols trans_violations transition_violations "
            "max_transition_violations slew_violation_count summary.slew.violations "
            "slew.violations check_slew",
        ),
        (
            "Max Cap Violations",
            "cap_violations max_cap_violations cap_viols capacitance_violations "
            "max_capacitance_violations cap_violation_count summary.cap.violations "
            "cap.violations check_cap",
        ),
        (
            "Max Fanout Violations",
            "fanout_violations max_fanout_violations fanout_viols fanout_violation_count "
            "summary.fanout.violations fanout.violations check_fanout",
        ),
        (
            "Critical Path Delay",
            "critical_path_delay critical_path_delay_ns crit_path_delay data_path_delay "
            "arrival_time data_arrival_time path_delay worst_path_delay",
        ),
    )
    # A met setup slack does not prove the DRC limits were checked: leave
    # unmeasured violation counts unknown instead of inventing zeros.
    slew_violations, cap_violations, fanout_violations, critical_path_delay_ns = (
        q("Timing", label, _drv_stages, raw.split())[0] for label, raw in _drv_specs
    )
    if critical_path_delay_ns is None and not sta_fmax_unavailable:
        if target_clock_period_ns is not None and derived_setup_wns_ns is not None:
            derived = target_clock_period_ns - derived_setup_wns_ns
            if derived > 0:
                critical_path_delay_ns = round(derived, 3)
        elif fmax_mhz is not None and fmax_mhz > 0:
            critical_path_delay_ns = round(1000 / fmax_mhz, 3)

    return TimingMetrics(
        target_clock_period_ns=target_clock_period_ns,
        target_frequency_mhz=target_frequency_mhz,
        fmax_mhz=fmax_mhz,
        reg2reg_fmax_mhz=reg2reg_fmax_mhz,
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
