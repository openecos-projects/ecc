"""Level-2/Level-3 derived feature computation (spec §6).

Every division demands an explicit finite, positive denominator; when a
denominator is zero, missing, or non-finite the feature evaluates to
None with state UNKNOWN — epsilon padding is prohibited because it
destroys exact algebraic identities. Cross-stage route ratios stay
UNKNOWN unless net compatibility is EXACT (D-C ladder).
"""

import dataclasses
from math import log1p

from chipcompiler.analysis.qor import feature_registry
from chipcompiler.analysis.qor.artifacts import LayoutRouteFacts
from chipcompiler.analysis.qor.calibration import (
    ROBUSTNESS_CONTRIBUTOR_WATCH,
)
from chipcompiler.analysis.qor.compatibility import EXACT_COMPATIBLE, Compatibility
from chipcompiler.analysis.qor.congestion import congestion_severity
from chipcompiler.analysis.qor.loader import QorInputs
from chipcompiler.analysis.qor.models import FeatureRecord, SourceArtifact
from chipcompiler.analysis.qor.supplementary import supplementary_features


@dataclasses.dataclass
class FeatureBundle:
    features: dict[str, FeatureRecord]
    # Raw scalars reused by dimension/evaluation layers.
    i_place: float | None = None
    i_route: float | None = None
    i_total: float | None = None
    congestion_severity: float | None = None
    cts_imbalance: float | None = None
    pvt_setup_disp: float | None = None
    pvt_hold_disp: float | None = None
    compatibility: Compatibility | None = None
    # Published-only observability features; kept separate from ``features`` so no
    # dimension, evidence, or diagnosis consumer reads them.
    supplementary: dict = dataclasses.field(default_factory=dict)

    place_congestion_severity: float | None = None
    i_signal: float | None = None
    via_per_pin: float | None = None
    std_cell_utilization: float | None = None
    area_growth: float | None = None
    clock_skew_ratio: float | None = None
    pvt_setup_spread: float | None = None
    pvt_hold_spread_ns: float | None = None
    drv_penalty: float | None = None
    emir_ir_drop_pct: float | None = None
    emir_vdd_worst_drop_pct: float | None = None
    emir_vss_worst_bounce_pct: float | None = None
    emir_em_violations: float | None = None
    pad_limited: bool = False
    post_route: bool = False

    def records(self) -> list:
        return list(self.features.values())


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None:
        return None
    if denominator <= 0:
        return None
    return numerator / denominator


def _record(
    bundle_features,
    inputs,
    feature_id,
    value,
    state,
    interpretation="",
    compatibility=None,
    input_metric_ids=None,
    *,
    source_paths: tuple[str | None, ...] = (),
):
    metric_ids = (
        input_metric_ids or feature_registry.FEATURE_REGISTRY[feature_id]["input_metric_ids"]
    )
    artifacts = feature_registry.metric_artifacts(inputs, metric_ids)
    artifacts.extend(
        SourceArtifact(feature_id, path, "") for path in dict.fromkeys(source_paths) if path
    )
    bundle_features[feature_id] = feature_registry.make_record(
        feature_id,
        value,
        state,
        artifacts,
        interpretation=interpretation,
        compatibility=compatibility,
        input_metric_ids=metric_ids,
    )


def _inflation_state(value, preferred, fail):
    if value is None:
        return "UNKNOWN"
    if value <= preferred:
        return "PASS"
    if value < fail:
        return "WATCH"
    return "FAIL"


def compute_features(inputs: QorInputs) -> FeatureBundle:
    from chipcompiler.analysis.qor.compatibility import evaluate_route_compatibility

    f: dict = {}

    leak = inputs.value("synthesis_power_leakage_uw")
    dynamic = inputs.value("synthesis_power_dynamic_uw")
    leak_frac = _ratio(leak, dynamic + leak if dynamic is not None and leak is not None else None)
    _record(
        f,
        inputs,
        "F_SYN_LEAK_FRAC",
        leak_frac,
        "PASS" if leak_frac is not None else "UNKNOWN",
        "Static leakage share of synthesized netlist power.",
    )

    power_metric_ids = ("power_analysis_dynamic_uw", "power_analysis_leakage_uw")
    power_values = [
        record.value
        for metric_id in power_metric_ids
        if (record := inputs.metrics.get(metric_id)) and record.step == "power_analysis"
    ]
    if len(power_values) == 2:
        dynamic, leak = power_values
        power_leak_frac = _ratio(leak, dynamic + leak)
    else:
        power_metric_ids = None
        power_leak_frac = None
    _record(
        f,
        inputs,
        "F_PWR_LEAK_FRAC",
        power_leak_frac,
        "PASS" if power_leak_frac is not None else "UNKNOWN",
        "Static leakage share of signoff power analysis.",
        input_metric_ids=power_metric_ids,
    )

    cell_area = inputs.value("synthesis_cell_area")
    core_area = inputs.value("core_area")
    plan_density = _ratio(cell_area, core_area)
    _record(
        f,
        inputs,
        "F_PLAN_DENSITY",
        plan_density,
        "PASS" if plan_density is not None else "UNKNOWN",
        "Early floorplanning feasibility indicator; not placement utilization.",
    )

    i_place = _ratio(inputs.value("place_grwl"), inputs.value("place_hpwl"))
    _record(
        f,
        inputs,
        "F_PL_I_PLACE",
        i_place,
        _inflation_state(
            i_place, inputs.calibration.tau_i_pref, inputs.calibration.tau_i_place_fail
        ),
        "Global-routing realization overhead relative to the HPWL baseline.",
    )

    cong_total = inputs.value("place_congestion_egr_overflow_total")
    cong_conc = _ratio(inputs.value("place_congestion_egr_overflow_max"), cong_total)
    _record(
        f,
        inputs,
        "F_PL_CONG_CONC",
        cong_conc,
        "PASS" if cong_conc is not None else "UNKNOWN",
        "Spatial congestion localization (peak bin share of total overflow).",
    )

    b_max = inputs.value("clock_path_max_buffer")
    b_min = inputs.value("clock_path_min_buffer")
    imbalance = None
    if b_max is not None and b_max >= 1 and b_min is not None and b_min <= b_max:
        imbalance = (b_max - b_min) / b_max
    _record(
        f,
        inputs,
        "F_CTS_BUF_IMBAL",
        imbalance,
        (
            "PASS"
            if imbalance is not None and imbalance < ROBUSTNESS_CONTRIBUTOR_WATCH
            else "WATCH"
            if imbalance is not None
            else "UNKNOWN"
        ),
        "Structural clock sink path depth asymmetry; hold risk proxy.",
    )

    compatibility = evaluate_route_compatibility(cts_transformed=_cts_transformed(inputs))
    route_wl = inputs.value("route_wirelength")
    i_route = None
    i_total = None
    route_note = ""
    if compatibility.status == EXACT_COMPATIBLE:
        i_route = _ratio(route_wl, inputs.value("place_grwl"))
        i_total = _ratio(route_wl, inputs.value("place_hpwl"))
    else:
        route_note = "Route side INCOMPATIBLE; ratios evaluate strictly to UNKNOWN."

    _record(
        f,
        inputs,
        "F_RT_I_ROUTE",
        i_route,
        _inflation_state(
            i_route, inputs.calibration.tau_i_pref, inputs.calibration.tau_i_route_fail
        )
        if route_wl is not None
        else "UNKNOWN",
        "Detailed-routing inflation relative to global routing." + route_note,
        compatibility=compatibility.to_contract(),
    )
    _record(
        f,
        inputs,
        "F_RT_I_TOTAL",
        i_total,
        _inflation_state(
            i_total, inputs.calibration.tau_i_pref, inputs.calibration.tau_i_route_fail
        )
        if route_wl is not None
        else "UNKNOWN",
        "Total realized interconnect inflation over the HPWL baseline." + route_note,
        compatibility=compatibility.to_contract(),
    )

    via_density = _ratio(inputs.value("route_via_count"), route_wl)
    _record(
        f,
        inputs,
        "F_RT_VIA_DENSITY",
        via_density,
        "PASS" if via_density is not None else "UNKNOWN",
        "Cut via count per routed micron; manufacturing complexity proxy.",
    )

    coupling = _ratio(
        inputs.value("rcx_worst_coupling_capacitance_ff"),
        inputs.value("rcx_worst_total_capacitance_ff"),
    )
    _record(
        f,
        inputs,
        "F_RCX_CPL_FRAC",
        coupling,
        "PASS" if coupling is not None else "UNKNOWN",
        "Parasitic lateral coupling share; crosstalk susceptibility indicator.",
    )

    tclk = inputs.tclk_ns
    ws = inputs.value("sta_setup_wns")
    headroom = _ratio(ws, tclk) if tclk else None
    _record(
        f,
        inputs,
        "F_STA_HEADROOM",
        headroom,
        _headroom_state(ws, tclk, inputs.calibration),
        "Normalized signed setup slack headroom.",
    )

    frequency_margin = None
    if ws is not None and tclk and tclk - ws > 0:
        target_frequency = 1000.0 / tclk
        achieved_frequency = 1000.0 / (tclk - ws)
        frequency_margin = (achieved_frequency - target_frequency) / target_frequency
    _record(
        f,
        inputs,
        "F_STA_FREQ_MARGIN",
        frequency_margin,
        "OPPORTUNITY" if frequency_margin is not None and frequency_margin >= 0 else "UNKNOWN",
        "Derived frequency margin relative to the target clock period.",
    )

    setup_ws_values = [corner.setup_ws for corner in inputs.corners]
    hold_ws_values = [corner.hold_ws for corner in inputs.corners if corner.hold_ws is not None]
    delta_setup = max(setup_ws_values) - min(setup_ws_values) if setup_ws_values else None
    delta_hold = max(hold_ws_values) - min(hold_ws_values) if len(hold_ws_values) >= 2 else None
    pvt_setup = _ratio(delta_setup, tclk) if tclk else None
    pvt_hold = _ratio(delta_hold, tclk) if tclk else None
    pvt_values = [value for value in (pvt_setup, pvt_hold) if value is not None]
    pvt_max: float | None = max(pvt_values) if pvt_values else None
    _record(
        f,
        inputs,
        "F_STA_PVT_SETUP_DISP",
        pvt_setup,
        "PASS" if pvt_setup is not None else "UNKNOWN",
        "Setup timing sensitivity to multi-corner PVT variations.",
    )
    _record(
        f,
        inputs,
        "F_STA_PVT_HOLD_DISP",
        pvt_hold,
        "PASS" if pvt_hold is not None else "UNKNOWN",
        "Hold timing sensitivity to multi-corner PVT variations.",
    )
    _record(
        f,
        inputs,
        "F_STA_PVT_MAX_DISP",
        pvt_max,
        "PASS" if pvt_max is not None else "UNKNOWN",
        "Maximum combined timing sensitivity across PVT corners.",
    )

    bundle = FeatureBundle(
        features=f,
        supplementary=supplementary_features(inputs),
        i_place=i_place,
        i_route=i_route,
        i_total=i_total,
        cts_imbalance=imbalance,
        pvt_setup_disp=pvt_setup,
        pvt_hold_disp=pvt_hold,
        compatibility=compatibility,
    )

    _physical_features(bundle, inputs)
    bundle.supplementary["F_STA_HOLD_HEADROOM"] = bundle.features["F_STA_HOLD_HEADROOM"]
    return bundle


def _physical_features(bundle: FeatureBundle, inputs: QorInputs) -> None:
    layout = inputs.layout_route or LayoutRouteFacts()
    bundle.i_signal = _ratio(layout.route_signal_wirelength, inputs.value("place_hpwl"))
    bundle.via_per_pin = _ratio(inputs.value("route_via_count"), layout.route_pin_count)
    la = inputs.value("route_la_total_overflow")
    dr = inputs.value("route_dr_total_violation_count")
    bundle.post_route = (
        bundle.i_total is not None
        or bundle.i_signal is not None
        or (
            inputs.value("route_wirelength") is not None
            and (inputs.step_state("routing") == "Success" or la is not None)
        )
    )
    fraction, bundle.place_congestion_severity, bundle.congestion_severity = congestion_severity(
        inputs, post_route=bundle.post_route
    )
    if layout.core_area is not None and layout.macro_area is not None:
        bundle.std_cell_utilization = _ratio(
            layout.prefiller_std_cell_area, layout.core_area - layout.macro_area
        )
    bundle.pad_limited = layout.pad_limited
    bundle.area_growth = _ratio(layout.prefiller_std_cell_area, layout.init_std_cell_area)
    if inputs.clock_skew:
        bundle.clock_skew_ratio = _ratio(inputs.clock_skew.clock_skew_ns, inputs.tclk_ns)
    setup = [c.setup_ws for c in inputs.corners]
    holds = [c.hold_ws for c in inputs.corners if c.hold_ws is not None]
    if setup and inputs.tclk_ns:
        bundle.pvt_setup_spread = _ratio(max(setup) - min(setup), inputs.tclk_ns - min(setup))
    if len(holds) >= 2 and not inputs.sta_setup_only:
        bundle.pvt_hold_spread_ns = max(holds) - min(holds)
    hold = None if inputs.sta_setup_only else inputs.value("sta_hold_wns")
    drv_counts = [
        value
        for key in feature_registry.FEATURE_REGISTRY["F_STA_DRV_PENALTY"]["input_metric_ids"]
        if (value := inputs.value(key)) is not None
    ]
    if drv_counts:
        drv = max(0.0, sum(drv_counts))
        bundle.drv_penalty = min(
            inputs.calibration.drv_penalty_cap,
            0.04 * log1p(drv) + 0.5 * drv / max(100.0, layout.route_net_count or 100.0),
        )
    if inputs.emir:
        bundle.emir_ir_drop_pct = inputs.emir.max_ir_drop_pct
        bundle.emir_vdd_worst_drop_pct = inputs.emir.vdd_worst_drop_pct
        bundle.emir_vss_worst_bounce_pct = inputs.emir.vss_worst_bounce_pct
        bundle.emir_em_violations = inputs.emir.em_violations
    core_source = inputs.core_egr.source_path if inputs.core_egr else inputs.egr_grid_source_path
    skew_source = inputs.clock_skew.source_path if inputs.clock_skew else None
    for feature_id, value, paths in (
        ("F_STA_HOLD_HEADROOM", hold, ()),
        ("F_STA_DRV_PENALTY", bundle.drv_penalty, (layout.route_db_source_path,)),
        ("F_PL_CORE_EGR_OVERFLOW_FRAC", fraction, (core_source,)),
        ("F_RT_I_SIGNAL", bundle.i_signal, (layout.route_db_source_path,)),
        ("F_RT_VIA_PER_PIN", bundle.via_per_pin, (layout.route_db_source_path,)),
        ("F_RT_LA_OVERFLOW", la, ()),
        ("F_RT_DR_VIOLATIONS", dr, ()),
        ("F_AREA_STD_UTIL", bundle.std_cell_utilization, (layout.prefiller_source_path,)),
        (
            "F_AREA_BACKEND_GROWTH",
            bundle.area_growth,
            (layout.prefiller_source_path, layout.init_source_path),
        ),
        ("F_CTS_SKEW_RATIO", bundle.clock_skew_ratio, (skew_source,)),
        ("F_STA_PVT_SETUP_SPREAD", bundle.pvt_setup_spread, ()),
        ("F_STA_PVT_HOLD_SPREAD", bundle.pvt_hold_spread_ns, ()),
        (
            "F_EMIR_IR_DROP_PCT",
            bundle.emir_ir_drop_pct,
            (inputs.emir.ir_source_path if inputs.emir else None,),
        ),
        (
            "F_EMIR_VDD_WORST_DROP_PCT",
            bundle.emir_vdd_worst_drop_pct,
            (inputs.emir.ir_source_path if inputs.emir else None,),
        ),
        (
            "F_EMIR_VSS_WORST_BOUNCE_PCT",
            bundle.emir_vss_worst_bounce_pct,
            (inputs.emir.ir_source_path if inputs.emir else None,),
        ),
        (
            "F_EMIR_EM_VIOLATIONS",
            bundle.emir_em_violations,
            (inputs.emir.em_source_path if inputs.emir else None,),
        ),
    ):
        state = "UNKNOWN" if value is None else "PASS"
        if feature_id == "F_STA_HOLD_HEADROOM" and value is not None:
            state = _slack_state(value, inputs.calibration.hold_guardband_ns)
        elif (
            (
                feature_id
                in (
                    "F_EMIR_EM_VIOLATIONS",
                    "F_RT_DR_VIOLATIONS",
                    "F_RT_LA_OVERFLOW",
                    "F_STA_DRV_PENALTY",
                )
                and value
            )
            or feature_id == "F_EMIR_IR_DROP_PCT"
            and value is not None
            and (value > 0.05 or (inputs.emir and inputs.emir.advisory_only))
        ):
            state = "WATCH"
        _record(
            bundle.features,
            inputs,
            feature_id,
            value,
            state,
            interpretation="Advisory EMIR only. IR excluded from robustness scoring."
            if feature_id == "F_EMIR_IR_DROP_PCT" and inputs.emir and inputs.emir.advisory_only
            else "",
            source_paths=paths if value is not None else (),
        )


def _slack_state(slack: float, guardband: float) -> str:
    if slack < 0:
        return "FAIL"
    return "WATCH" if slack < guardband else "PASS"


def _headroom_state(ws, tclk, cfg):
    if ws is None or not tclk:
        return "UNKNOWN"
    guardband = cfg.guardband_fraction * tclk
    over_provision = cfg.over_provision_fraction * tclk
    return "OPPORTUNITY" if ws > over_provision else _slack_state(ws, guardband)


def _cts_transformed(inputs) -> bool:
    """True when CTS ran and its buffer population is present or unknown.

    A completed CTS step inserts clock-tree nets; only an explicitly
    measured zero buffer/inverter population (CTS step succeeded with a
    counted empty insertion, e.g. no clock or direct conversion) keeps
    the identity mapping.
    """
    if inputs.step_state("cts") != "Success":
        return False
    buffers = inputs.value("cts_buffer_count")
    inverters = inputs.value("cts_inverter_count")
    if buffers is None or inverters is None:
        return True
    return buffers + inverters > 0
