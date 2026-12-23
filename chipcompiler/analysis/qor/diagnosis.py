"""Deterministic diagnosis and intervention engine (spec §11).

Observations use strictly non-causal language: cross-stage deltas are
"consumed" or "associated", never "caused". Severities are closed-form;
signoff gate violations always outrank quality bottlenecks
(Sgate >= 0.80 > Sbottleneck) while keeping magnitude information.
"""

from chipcompiler.analysis.qor import interventions as iv
from chipcompiler.analysis.qor.calibration import (
    HARDEN_DELIVERABLE_COUNT,
    TAU_DRC_REF,
    TAU_LVS_REF,
    clamp01,
    suggested_frequency_mhz,
)
from chipcompiler.analysis.qor.gate_catalog import gate_repair_owner
from chipcompiler.analysis.qor.models import Diagnosis, SupportingMetric
from chipcompiler.analysis.qor.prescriptions import (
    classify_setup_root_cause,
    detect_p0_area_failure,
)

# Quality dimensions start counting as bottlenecks below this coordinate.
BOTTLENECK_THRESHOLD = 80.0

_GATE_PRIORITY_TIER: dict[str, int] = {
    "GATE_DRC": 1,
    "GATE_LVS": 1,
    "GATE_ANTENNA": 1,
    "GATE_LEC": 1,
    "GATE_HARDEN_ARTIFACTS": 1,
    "GATE_HOLD_SLACK": 2,
    "GATE_HOLD_NVP": 2,
    "GATE_MAX_TRANSITION": 3,
    "GATE_MAX_CAPACITANCE": 3,
    "GATE_MAX_FANOUT": 3,
    "GATE_SETUP_SLACK": 4,
    "GATE_SETUP_NVP": 4,
}


def build_diagnoses(feasibility, dimensions, bundle, inputs) -> list:
    diagnoses = []
    p0 = detect_p0_area_failure(inputs, bundle)
    if p0 is not None:
        diagnoses.append(_p0_area_diagnosis(p0[0], p0[1], inputs))

    failed_ids = {gate.id for gate in feasibility.gates if gate.state == "failed"}
    for gate in feasibility.gates:
        if gate.state != "failed":
            continue
        # Deduplicate NVP into its parent slack gate when both failed; keep NVP
        # standalone if only NVP failed (e.g. inconsistent evidence fixture).
        if gate.id == "GATE_SETUP_NVP" and "GATE_SETUP_SLACK" in failed_ids:
            continue
        if gate.id == "GATE_HOLD_NVP" and "GATE_HOLD_SLACK" in failed_ids:
            continue
        diagnoses.append(_gate_diagnosis(gate, inputs, bundle, failed_ids=failed_ids))

    # Never suppress bottleneck, opportunity, or congestion diagnoses when
    # feasibility is PHYSICAL_FAIL so blocked designs still get root-cause insight.
    for dimension in dimensions.values():
        if dimension.value is not None and dimension.value < BOTTLENECK_THRESHOLD:
            diagnoses.append(_bottleneck_diagnosis(dimension))
    diagnoses.extend(_opportunity_diagnoses(bundle, inputs))
    if bundle.congestion_severity is not None and bundle.congestion_severity > (
        0.15 if bundle.post_route else 0.25
    ):
        diagnoses.append(_congestion_diagnosis(bundle))
    diagnoses.extend(_advisories(bundle, inputs))
    return sorted(diagnoses, key=lambda d: (d.priority_tier, -d.severity, d.diagnosis_id))


def _p0_area_diagnosis(root_cause_code: str, failed_step: str, inputs) -> Diagnosis:
    is_mpc66 = root_cause_code == "area.mpc66_io_overhead"
    patch = (
        {"floorplan.core_util": 0.25, "placement:place.cell_padding_sites": 0}
        if is_mpc66
        else {"floorplan.core_util": 0.45, "placement:place.cell_padding_sites": 0}
    )
    interpretation = (
        f"Early PNR step '{failed_step}' did not complete on a tiny MPC66 design; "
        "fixed IO ring overhead is associated with utilization overflow."
        if is_mpc66
        else f"Early PNR step '{failed_step}' did not complete; core area headroom or "
        "legalization feasibility is associated with the failure."
    )
    validation = (
        "Rerun from pre_floorplan after lowering floorplan.core_util and confirm legalization."
    )
    return Diagnosis(
        diagnosis_id="diag.flow.area_infeasible",
        state="FAIL",
        severity=1.0,
        diagnosis_confidence="HIGH",
        trigger_features=[],
        supporting_metrics=[
            m
            for key in ("synthesis_cell_count", "core_utilization")
            if (m := _supporting(inputs, key)) is not None
        ],
        interpretation=interpretation,
        affected_dimensions=["area"],
        interventions=[
            iv.make(
                "Intervention hypothesis: expand floorplan headroom (lower floorplan.core_util) "
                "and disable cell padding before retrying from pre_floorplan.",
                iv.TIER_1,
                confidence="HIGH",
                parameter_knob="floorplan.core_util",
                validation_procedure=validation,
                rerun_from_step="pre_floorplan",
                param_patch=patch,
            )
        ],
        intervention_confidence="HIGH",
        validation_required=validation,
        priority_tier=0,
        root_cause_code=root_cause_code,
    )


def _supporting(inputs, metric_id, unit=""):
    record = inputs.metrics.get(metric_id)
    if record is None:
        return None
    return SupportingMetric(
        name=metric_id,
        value=record.value,
        unit=unit or record.unit,
        source=inputs.source_path(metric_id),
    )


def _gate_magnitude(gate, inputs):
    """Normalized violation magnitude in (0, 1] for a failed gate (eq. 49-54)."""
    value = inputs.value(gate.metrics[0]) if gate.metrics else None
    if value is None:
        return 1.0
    if gate.id == "GATE_HOLD_SLACK":
        return max(clamp01(abs(value) / inputs.calibration.hold_fail_ns), 1e-9)
    if gate.id == "GATE_SETUP_SLACK":
        scale = inputs.calibration.timing_fail_fraction * inputs.tclk_ns if inputs.tclk_ns else None
        if not scale:
            return 1.0
        return max(clamp01(abs(value) / scale), 1e-9)
    if gate.id in ("GATE_SETUP_NVP", "GATE_HOLD_NVP"):
        # Per-endpoint normalization needs the endpoint population, which
        # the artifacts do not carry; any violation counts as full band.
        return 1.0
    if gate.id in ("GATE_MAX_TRANSITION", "GATE_MAX_CAPACITANCE", "GATE_MAX_FANOUT"):
        nets = inputs.layout_route.route_net_count if inputs.layout_route else None
        return clamp01(value / max(20.0, 0.01 * (nets or 0)))
    if gate.id == "GATE_DRC":
        return max(clamp01(value / TAU_DRC_REF), 1e-9)
    if gate.id == "GATE_LVS":
        return max(clamp01(value / TAU_LVS_REF), 1e-9)
    if gate.id == "GATE_HARDEN_ARTIFACTS":
        return max(clamp01(value / HARDEN_DELIVERABLE_COUNT), 1e-9)
    return 1.0


def _repair_owner_hypothesis(gate_id: str, fallback: str) -> str:
    """The repair hypothesis, naming the step that owns fixing *gate_id*."""
    owner = gate_repair_owner(gate_id)
    if owner is None:
        return fallback
    return (
        f"Repair is owned by the {owner} step, whose sizing passes run before "
        "routing: rerun the flow from there after adjusting the timing_opt "
        f"parameters. {fallback}"
    )


def _repair_owner_validation(gate_id: str, fallback: str) -> str:
    owner = gate_repair_owner(gate_id)
    if owner is None:
        return fallback
    return f"Rerun from {owner} through the signoff steps and confirm closure with STA."


def _gate_root_cause_and_patch(gate, inputs, bundle):
    if gate.id == "GATE_LEC":
        return "physical.lec_fail", "synthesis", None
    if gate.id == "GATE_HARDEN_ARTIFACTS":
        return "physical.harden_artifacts", "harden", None
    if gate.id in ("GATE_DRC", "GATE_LVS", "GATE_ANTENNA"):
        return (
            "physical.drc_lvs",
            "pre_floorplan",
            {
                "floorplan.core_util": 0.42,
                "placement:place.routability_opt_flag": 1,
                "placement:place.timing_objective_lane": "timing_slew_cap",
            },
        )
    if gate.id in ("GATE_HOLD_SLACK", "GATE_HOLD_NVP"):
        return "hold.violation", "timing_optimization", {"timing_opt.hold_margin": 0.14}
    if gate.id in ("GATE_MAX_TRANSITION", "GATE_MAX_CAPACITANCE", "GATE_MAX_FANOUT"):
        return (
            "tdrc.slew_cap_violation",
            "placement",
            {
                "placement:place.timing_objective_lane": "timing_slew_cap",
                "placement:place.timing_sizing_action": "up",
                "placement:place.routability_opt_flag": 1,
            },
        )
    if gate.id in ("GATE_SETUP_SLACK", "GATE_SETUP_NVP"):
        cause = classify_setup_root_cause(inputs, bundle)
        if cause == "setup.io_constraints":
            return cause, None, {}
        if cause == "setup.caused_by_hold_bloat":
            return cause, "timing_optimization", {"timing_opt.hold_margin": 0.05}
        if cause == "setup.caused_by_drv_slew":
            return (
                cause,
                "placement",
                {
                    "placement:place.timing_objective_lane": "timing_slew_cap",
                    "placement:place.timing_sizing_action": "up",
                    "placement:place.routability_opt_flag": 1,
                },
            )
        if cause == "setup.caused_by_congestion":
            return (
                cause,
                "pre_floorplan",
                {
                    "floorplan.core_util": 0.45,
                    "placement:place.routability_opt_flag": 1,
                    "placement:place.timing_objective_lane": "timing_slew_cap",
                },
            )
        if cause == "setup.rtl_logic_depth_bound":
            return cause, "synthesis", {"synthesis.strategy": "DELAY 6"}
        return (
            cause,
            "pre_floorplan",
            {
                "floorplan.core_util": 0.55,
                "placement:place.target_density": 0.65,
                "timing_opt.hold_margin": 0.05,
                "cts.skew_bound": "0.06",
                "route.RT.-enable_timing": "1",
            },
        )
    return None, None, None


def _gate_diagnosis(gate, inputs, bundle=None, *, failed_ids: set[str] | None = None) -> Diagnosis:
    magnitude = _gate_magnitude(gate, inputs)
    blocking = gate.blocks_tapeout
    severity = 0.80 + 0.20 * magnitude if blocking else 0.50 + 0.25 * magnitude
    extra_metrics: list[str] = []
    if failed_ids:
        if gate.id == "GATE_SETUP_SLACK" and "GATE_SETUP_NVP" in failed_ids:
            extra_metrics.append("sta_setup_violation_count")
        elif gate.id == "GATE_HOLD_SLACK" and "GATE_HOLD_NVP" in failed_ids:
            extra_metrics.append("sta_hold_violation_count")
    support = [
        metric
        for metric in (
            _supporting(inputs, metric_id)
            for metric_id in dict.fromkeys([*gate.metrics, *extra_metrics])
        )
        if metric is not None
    ]
    support_value = support[0].value if support else None
    numeric_support = support_value if isinstance(support_value, (int, float)) else None
    if gate.id in ("GATE_SETUP_SLACK", "GATE_HOLD_SLACK"):
        interpretation = (
            f"{gate.stage} signed worst slack is negative; {abs(numeric_support):g} ns of "
            "violation magnitude is present in the signoff timing reports."
            if numeric_support is not None
            else f"{gate.stage} signoff slack gate failed."
        )
        hypothesis = _repair_owner_hypothesis(
            gate.id,
            "Review the failing signoff timing paths and evaluate placement/routing "
            "adjustments correlated with slack recovery.",
        )
        validation = _repair_owner_validation(
            gate.id, "Rerun STA after implementation changes to confirm slack >= 0."
        )
    elif blocking:
        interpretation = (
            f"{gate.stage} signoff reports {numeric_support:g} violation(s); "
            "tapeout feasibility is blocked."
            if numeric_support is not None
            else (
                f"{gate.stage} signoff gate failed ({gate.reason})."
                if gate.reason
                else f"{gate.stage} signoff gate failed."
            )
        )
        hypothesis = _repair_owner_hypothesis(
            gate.id,
            f"Inspect the {gate.stage} violation reports and evaluate a corrective rerun "
            "of the responsible implementation step.",
        )
        validation = _repair_owner_validation(
            gate.id, f"Rerun the {gate.stage} signoff check and confirm a clean result."
        )
    else:
        interpretation = (
            f"{gate.stage} advisory check reports {numeric_support:g} violation(s); "
            "tapeout export is not blocked."
            if numeric_support is not None
            else f"{gate.stage} advisory gate reported violations; tapeout export is not blocked."
        )
        hypothesis = (
            f"Inspect the {gate.stage} violation reports and evaluate sizing/buffering "
            "adjustments for design-rule cleanup."
        )
        validation = f"Rerun {gate.stage} after optimization to confirm violations are resolved."
    root_cause_code, rerun_from, param_patch = (
        _gate_root_cause_and_patch(gate, inputs, bundle)
        if bundle is not None
        else (None, None, None)
    )
    if root_cause_code == "setup.io_constraints":
        hypothesis = "Check the clock and external delay budget of the worst I/O path."
        validation = (
            "Confirm the I/O assumptions against the interface specification and recheck STA."
        )
    return Diagnosis(
        diagnosis_id=f"diag.signoff.{gate.id.lower()}",
        state="FAIL" if blocking else "WATCH",
        severity=severity,
        diagnosis_confidence="HIGH",
        trigger_features=[],
        supporting_metrics=support,
        interpretation=interpretation,
        affected_dimensions=[gate.stage.lower()],
        interventions=[
            iv.make(
                f"Intervention hypothesis: {hypothesis}",
                iv.TIER_1 if blocking else iv.TIER_2,
                confidence="MEDIUM",
                validation_procedure=validation,
                rerun_from_step=rerun_from,
                param_patch=param_patch,
            )
        ],
        intervention_confidence="MEDIUM",
        validation_required=validation,
        priority_tier=_GATE_PRIORITY_TIER.get(gate.id, 1) if blocking else 5,
        root_cause_code=root_cause_code,
    )


def _bottleneck_diagnosis(dimension) -> Diagnosis:
    severity = min(0.79, clamp01((100.0 - dimension.value) / 100.0))
    knob = _DIMENSION_KNOBS.get(dimension.key, {})
    hypothesis = knob.get(
        "hypothesis",
        f"Evaluate parameter adjustments correlated with {dimension.key} quality recovery.",
    )
    validation = knob.get(
        "validation", "Rerun the flow after the change and compare the affected QoR dimension."
    )
    return Diagnosis(
        diagnosis_id=f"diag.quality.{dimension.key}",
        state=dimension.state if dimension.state in ("WATCH", "FAIL") else "WATCH",
        severity=severity,
        diagnosis_confidence="HIGH",
        trigger_features=[feature.feature_id for feature in dimension.features],
        supporting_metrics=[],
        interpretation=(
            f"{dimension.key} quality coordinate {dimension.value:.1f} is below the "
            f"{BOTTLENECK_THRESHOLD:g}-point bottleneck threshold."
        ),
        affected_dimensions=[dimension.key],
        interventions=[
            iv.make(
                f"Intervention hypothesis: {hypothesis}",
                iv.TIER_2,
                confidence=knob.get("confidence", "LOW"),
                parameter_knob=knob.get("knob"),
                validation_procedure=validation,
            )
        ],
        intervention_confidence=knob.get("confidence", "LOW"),
        validation_required=validation,
        priority_tier=4 if dimension.key == "timing" else 5,
    )


_DIMENSION_KNOBS = {
    "interconnect": {
        "hypothesis": (
            "evaluate routability-driven placement correlated with congestion reduction."
        ),
        "knob": "place.route_area_adjust_stop_ratio",
        "validation": (
            "Requires a trial placement and reroute to confirm congestion and wirelength."
        ),
        "confidence": "LOW",
    },
    "area": {
        "hypothesis": "evaluate core utilization targets closer to the placement sweet spot.",
        "validation": "Rerun floorplacement and compare area quality.",
    },
    "power": {
        "hypothesis": "review the declared power budget against measured signoff power.",
        "validation": "Rerun STA power analysis after power-focused optimization.",
    },
    "robustness": {
        "hypothesis": "evaluate clock tree balancing and multi-corner skew targets.",
        "validation": "Rerun CTS and signoff STA to compare dispersion.",
    },
}


def _opportunity_diagnoses(bundle, inputs) -> list:
    diagnoses = []
    ws = inputs.value("sta_setup_wns")
    tclk = inputs.tclk_ns
    if ws is not None and tclk:
        over = inputs.calibration.over_provision_fraction * tclk
        if ws > over:
            severity = clamp01((ws - over) / (tclk - over))
            support = _supporting(inputs, "sta_setup_wns", "ns")
            validation = (
                "Requires downsizing trials with signoff STA re-check to confirm timing holds."
            )
            # Same formula as the sta_suggested_frequency_mhz metric (see
            # calibration.suggested_frequency_mhz); ws > over puts it outside
            # the guard band by construction, so it only fails on bad input.
            suggestion = suggested_frequency_mhz(
                tclk, ws, inputs.calibration.over_provision_fraction
            )
            suggestion_text = (
                f" A clock target of {round(suggestion, 2):g} MHz would keep the "
                "same guard band at the tighter period."
                if suggestion
                else ""
            )
            diagnoses.append(
                Diagnosis(
                    diagnosis_id="diag.timing.over_provisioned",
                    state="OPPORTUNITY",
                    severity=severity,
                    diagnosis_confidence="HIGH",
                    trigger_features=["F_STA_HEADROOM"],
                    supporting_metrics=[support] if support else [],
                    interpretation=(
                        f"Timing margin (+{ws:g}ns) exceeds the over-provisioning threshold "
                        f"({over:g}ns); the timing target is loose for this design."
                        f"{suggestion_text}"
                    ),
                    affected_dimensions=["timing", "area", "power"],
                    interventions=[
                        iv.make(
                            "Intervention hypothesis: downsize drive strengths to recover "
                            "power and area correlated with the excess margin, or retire "
                            "the margin by raising design.frequency_mhz"
                            + (f" to {round(suggestion, 2):g} MHz" if suggestion else "")
                            + ".",
                            iv.TIER_3,
                            confidence="MEDIUM",
                            parameter_knob="design.frequency_mhz",
                            validation_procedure=validation,
                            rerun_from_step="synthesis",
                            param_patch={"synthesis.strategy": "AREA 2"},
                        )
                    ],
                    intervention_confidence="MEDIUM",
                    validation_required=validation,
                    priority_tier=6,
                    root_cause_code="timing.over_provisioned",
                )
            )
    return diagnoses


def _congestion_diagnosis(bundle) -> Diagnosis:
    severity = min(1.0, bundle.congestion_severity)
    validation = "Rerun placement/routing after density adjustments and compare overflow."
    return Diagnosis(
        diagnosis_id="diag.place.congestion",
        state="WATCH",
        severity=severity,
        diagnosis_confidence="HIGH",
        trigger_features=["F_PL_CONG_CONC", "S_CONG"],
        supporting_metrics=[],
        interpretation=(
            "Placement congestion proxies are associated with elevated routing demand "
            f"(severity {severity:g})."
        ),
        affected_dimensions=["interconnect"],
        interventions=[
            iv.make(
                "Intervention hypothesis: evaluate placement density or routing capacity "
                "adjustments correlated with overflow reduction.",
                iv.TIER_2,
                confidence="LOW",
                validation_procedure=validation,
            )
        ],
        intervention_confidence="LOW",
        validation_required=validation,
        priority_tier=5,
    )


def _advisories(bundle, inputs) -> list[Diagnosis]:
    hold = inputs.value("sta_hold_wns")
    leak = bundle.features["F_PWR_LEAK_FRAC"].value
    emir_synthetic = bool(inputs.emir and getattr(inputs.emir, "is_synthetic", False))
    watches = (
        (
            not inputs.sta_setup_only
            and hold is not None
            and 0 <= hold < inputs.calibration.hold_guardband_ns,
            "diag.sta.hold_margin_thin",
            "timing",
            "F_STA_HOLD_HEADROOM",
            "Hold slack is below the calibrated margin.",
            0.2,
            5,
        ),
        (
            leak is not None and leak > 0.4,
            "diag.power.leakage_high",
            "power",
            "F_PWR_LEAK_FRAC",
            "Leakage exceeds 40% of measured power.",
            0.3,
            5,
        ),
        (
            not emir_synthetic
            and bundle.emir_ir_drop_pct is not None
            and bundle.emir_ir_drop_pct > 0.05,
            "diag.emir.ir_drop_elevated",
            "robustness",
            "F_EMIR_IR_DROP_PCT",
            "Worst power-grid voltage deviation (max of VDD IR drop "
            "and VSS ground bounce) exceeds 5%.",
            0.4,
            5,
        ),
    )
    diagnoses = [
        Diagnosis(
            key,
            "WATCH",
            severity,
            "HIGH",
            [feature],
            [],
            message,
            [dimension],
            [],
            "LOW",
            priority_tier=tier,
        )
        for active, key, dimension, feature, message, severity, tier in watches
        if active
    ]
    overflow = inputs.value("route_la_total_overflow")
    violations = inputs.value("route_dr_total_violation_count")
    if (overflow or 0) > 0 or (violations or 0) > 0:
        validation = (
            "Rerun placement and routing to confirm zero layer-assignment overflow "
            "and detailed-route violations."
        )
        diagnoses.append(
            Diagnosis(
                diagnosis_id="diag.route.congestion",
                state="WATCH",
                severity=0.79,
                diagnosis_confidence="HIGH",
                trigger_features=["F_RT_DR_VIOLATIONS" if violations else "F_RT_LA_OVERFLOW"],
                supporting_metrics=[
                    metric
                    for key in ("route_la_total_overflow", "route_dr_total_violation_count")
                    if (metric := _supporting(inputs, key)) is not None and metric.value is not None
                ],
                interpretation=(
                    "Routing reports layer-assignment overflow or detailed-route violations."
                ),
                affected_dimensions=["interconnect"],
                interventions=[
                    iv.make(
                        "Intervention hypothesis: adjust the placement area adjustment stop ratio "
                        "to evaluate its effect on routing congestion.",
                        iv.TIER_2,
                        confidence="MEDIUM",
                        parameter_knob="place.route_area_adjust_stop_ratio",
                        validation_procedure=validation,
                        rerun_from_step="pre_floorplan",
                        param_patch={
                            "floorplan.core_util": 0.42,
                            "placement:place.routability_opt_flag": 1,
                            "placement:place.timing_objective_lane": "timing_slew_cap",
                        },
                    )
                ],
                intervention_confidence="MEDIUM",
                validation_required=validation,
                priority_tier=1,
                root_cause_code="physical.congestion_cliff",
            )
        )
    return diagnoses
