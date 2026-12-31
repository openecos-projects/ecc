"""7-level physical root-cause triage and actionable prescriptions (V5).

Strict physical priority ordering (P0..P6):
  P0 (0): Incomplete physical step and input checks
  P1 (1): Physical DRC / LVS / Antenna / LEC / Congestion cliff
  P2 (2): Residual Hold violation
  P3 (3): Blocking electrical TDRC (max_transition / max_capacitance / max_fanout)
  P4 (4): Setup / Fmax shortfall
  P5 (5): Advisory DRV / Area / Power / Robustness optimization
  P6 (6): Over-provisioned timing opportunity
"""

import json
import shlex
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from chipcompiler.analysis.qor.models import ActionablePrescription, CriticalPathAnatomy
from chipcompiler.analysis.qor.triage import (
    classify_setup_root_cause,
    congestion_core_util,
    current_std_ut,
    detect_p0_area_failure,
    effective_hold_margin,
    routed_congestion,
    tdrc_total,
)
from chipcompiler.data.config_params.capabilities import (
    DIE_MODE,
    is_fixed_outline,
    recommendation_allowed,
)
from chipcompiler.data.config_params.scope import split_step_key
from chipcompiler.data.parameter_schema import lookup_schema, validate_schema_type, validate_value
from chipcompiler.data.types import StateEnum, StepEnum


def format_cli_command(rerun_from_step: str | None, param_patch: Mapping[str, Any]) -> str:
    """Fork before editing. A resumed run does not accept creation-time overrides."""
    if not param_patch or not rerun_from_step:
        return ""
    settings = []
    for key, value in param_patch.items():
        rendered = value if isinstance(value, str) else json.dumps(value, allow_nan=False)
        settings.append("--set " + shlex.quote(f"{key}={rendered}"))
    target = '--project "$PROJECT" --workspace "$CANDIDATE"'
    return (
        'ecc workspace fork "${WORKSPACE:?}" "${CANDIDATE:?}" --project "${PROJECT:?}" '
        f"--from {shlex.quote(rerun_from_step)} && "
        f"ecc param apply {target} {' '.join(settings)} && ecc run {target} --resume"
    )


def build_prescriptions(
    feasibility,
    dimensions,
    bundle,
    inputs,
    *,
    anatomy: CriticalPathAnatomy | None = None,
) -> list[ActionablePrescription]:
    """Build strictly prioritized (P0..P6), parameter-validated prescriptions."""
    path_anatomy = (
        anatomy if anatomy is not None else getattr(inputs, "critical_path_anatomy", None)
    )
    failed_gate_ids = {g.id for g in feasibility.gates if g.state == "failed"}

    std_ut = current_std_ut(inputs, bundle)
    drc = inputs.value("drc_count") or 0
    lvs = inputs.value("lvs_count") or 0
    ant = inputs.value("antenna_violation_count") or 0
    route_dr = inputs.value("route_dr_total_violation_count") or 0
    route_la = inputs.value("route_la_total_overflow") or 0
    setup_wns = inputs.value("sta_setup_wns")
    hold_wns = inputs.value("sta_hold_wns")
    tdrc = tdrc_total(inputs)
    tclk = inputs.tclk_ns

    hold_margin = effective_hold_margin(inputs)
    current = {
        "floorplan.core_util": inputs.current_core_util_param,
        "timing_opt.hold_margin": hold_margin,
        "cts.max_fanout": inputs.current_cts_max_fanout,
        **inputs.current_params,
    }
    fixed_outline = inputs.fixed_outline
    if fixed_outline is False and DIE_MODE in current:
        fixed_outline = is_fixed_outline(current[DIE_MODE])
    raw: list[tuple[int, int, ActionablePrescription]] = []
    completed = {
        step
        for step, state in inputs.flow_states.items()
        if state == StateEnum.Success and step not in inputs.skipped_steps
    }

    def _applicable(key: str, value: object) -> bool:
        if not recommendation_allowed(key, fixed_outline=fixed_outline):
            return False
        step, name = split_step_key(key)
        schema = lookup_schema(name)
        if not schema or not schema.in_flow(completed) or (step and step not in completed):
            return False
        parsed, error = validate_schema_type(value, schema)
        return not error and not validate_value(parsed, schema)

    def _add(
        tier: int,
        sub_rank: int,
        *,
        code: str,
        title: str,
        summary: str,
        rerun_from: str | None,
        recipe: str,
        patch: dict[str, Any],
        impact: str,
        guardrails: list[str],
        escalation: str | None = None,
        confidence: str = "MEDIUM",
    ) -> None:
        # A coupled recipe requires every consumer in the measured flow.
        if patch and (
            "GATE_LEC" in failed_gate_ids
            or rerun_from not in completed
            or not all(_applicable(key, value) for key, value in patch.items())
        ):
            return
        # Keep inspection guidance. Suppress an edit when nothing would change.
        if patch:
            patch = {key: value for key, value in patch.items() if current.get(key) != value}
            if not patch:
                return
            if recipe == "low_power_reclaim" and "synthesis.strategy" not in patch:
                rerun_from = "cts"
            if recipe == "hold_closure_9t" and "cts.skew_bound" not in patch:
                rerun_from = StepEnum.ROUTING.value
        raw.append(
            (
                tier,
                sub_rank,
                ActionablePrescription(
                    priority_rank=0,
                    priority_tier=tier,
                    root_cause_code=code,
                    title=title,
                    summary=summary,
                    rerun_from_step=rerun_from,
                    recommended_recipe=recipe,
                    param_patch=patch,
                    cli_command=format_cli_command(rerun_from, patch),
                    expected_impact=impact,
                    guardrails=guardrails,
                    escalation=escalation,
                    confidence=confidence,
                ),
            )
        )

    # A failure alone supplies no evidence for changing the die or padding.
    p0 = detect_p0_area_failure(inputs, bundle)
    if p0 is not None:
        code, step = p0
        followup = (
            "Check IO capacity and the prescribed outline."
            if code == "area.mpc66_io_overhead"
            else "Check the first failing input, tool log and resource report."
        )
        return [
            ActionablePrescription(
                priority_rank=1,
                priority_tier=0,
                root_cause_code=code,
                title=f"Inspect incomplete step {step}",
                summary=f"The step did not finish. {followup}",
                rerun_from_step=None,
                recommended_recipe="inspect_incomplete_step",
                param_patch={},
                cli_command="",
                expected_impact="Identify the failure before proposing a physical change.",
                guardrails=["Keep the current utilization, outline and placement padding."],
                confidence="LOW",
            )
        ]

    # --- P1: Physical DRC / LVS / Antenna / LEC / Congestion cliff -----------
    if "GATE_LEC" in failed_gate_ids:
        _add(
            1,
            0,
            code="physical.lec_fail",
            title="Post-route LEC equivalence failure",
            summary=(
                "Formal equivalence verification failed or proof is stale; "
                "resolve functional mismatch before backend tuning."
            ),
            rerun_from="synthesis",
            recipe="lec_debug",
            patch={},
            impact="Restores functional equivalence signoff gate.",
            guardrails=[
                "Never proceed to tapeout or timing/power tuning while LEC is not proven.",
            ],
            confidence="HIGH",
        )

    physical = {"GATE_DRC", "GATE_LVS", "GATE_ANTENNA"} & failed_gate_ids
    if physical or route_dr > 0 or route_la > 0:
        confirmed = routed_congestion(inputs) and "GATE_DRC" in physical
        target = None
        if confirmed and "GATE_LEC" not in failed_gate_ids and "pre_floorplan" in completed:
            target = congestion_core_util(
                current["floorplan.core_util"],
                route_la_total_overflow=route_la,
                drc_count=drc,
                fixed_outline=fixed_outline,
            )
        facts = [
            f"{name}={value:g}"
            for name, value in (
                ("DRC", drc),
                ("LVS", lvs),
                ("Antenna", ant),
                ("LA overflow", route_la),
                ("DR violations", route_dr),
            )
            if value > 0
        ]
        if std_ut is not None:
            facts.append(f"std_ut={std_ut:.3f}")
        details = ", ".join(facts) or ", ".join(sorted(physical))
        change = target is not None
        _add(
            1,
            1,
            code="physical.congestion_cliff" if confirmed else "physical.drc_lvs",
            title="Review routed congestion" if confirmed else "Inspect physical violations",
            summary=(
                f"{details}. Compare one change to the utilization target at {target:g}."
                if change
                else f"{details}. Inspect the rules, nets and locations at the current outline."
            ),
            rerun_from="pre_floorplan" if change else None,
            recipe="congestion_relief" if change else "inspect_physical_reports",
            patch={"floorplan.core_util": target} if change else {},
            impact="Recheck overflow, final DRC, LVS, antenna and timing on the same inputs.",
            guardrails=[
                "Keep fixed outlines unchanged. Check macro.placements and the IO ring together.",
                "Require LA overflow and multiple independent DRC violations for area changes.",
            ],
            confidence="MEDIUM",
        )

    if "GATE_HARDEN_ARTIFACTS" in failed_gate_ids:
        _add(
            1,
            2,
            code="physical.harden_artifacts",
            title="Missing harden deliverables",
            summary="Harden step did not publish all required GDS/LEF/LIB deliverables.",
            rerun_from="harden",
            recipe="harden_rerun",
            patch={},
            impact="Regenerates missing signoff deliverable files.",
            guardrails=["Check harden log for disk or library export errors before retrying."],
            confidence="HIGH",
        )

    # --- P2: Residual Hold violation -----------------------------------------
    hold_failed = bool(
        {"GATE_HOLD_SLACK", "GATE_HOLD_NVP"} & failed_gate_ids
        or (hold_wns is not None and hold_wns < 0.0)
    )
    if hold_failed:
        skew_high = (
            bundle.clock_skew_ratio is not None
            and bundle.clock_skew_ratio > inputs.calibration.tau_skew_pref
        )
        severe_hold = hold_wns is not None and hold_wns < -0.05
        rerun_step = StepEnum.CTS.value if (skew_high or severe_hold) else StepEnum.ROUTING.value
        target_margin = 0.14
        patch: dict[str, Any] = {}
        if (
            hold_margin is not None
            and hold_margin < target_margin
            and StepEnum.ROUTING.value in completed
        ):
            patch["timing_opt.hold_margin"] = target_margin
            if rerun_step == StepEnum.CTS:
                patch["cts.skew_bound"] = "0.05"
        hold_str = f"{hold_wns:.3f} ns" if hold_wns is not None else "negative"
        _add(
            2,
            0,
            code="hold.violation",
            title="Residual hold timing closure",
            summary=(
                f"Signoff hold slack is {hold_str}. Test a higher margin and check clock skew."
                if patch
                else f"Signoff hold slack is {hold_str}. Inspect short paths and clock skew."
            ),
            rerun_from=rerun_step if patch else None,
            recipe="hold_closure_9t" if patch else "inspect_hold_paths",
            patch=patch,
            impact="Recheck residual hold violations and setup margin across all corners.",
            guardrails=[
                "Keep the floorplan unchanged and preserve the current hold margin or raise it."
            ],
            confidence="MEDIUM",
        )

    # --- P3: Electrical TDRC -------------------------------------------------
    drv_ids = {"GATE_MAX_TRANSITION", "GATE_MAX_CAPACITANCE", "GATE_MAX_FANOUT"}
    failed_drv = drv_ids & failed_gate_ids
    if tdrc > 0 or failed_drv:
        blocking_drv = any(g.blocks_tapeout and g.id in failed_drv for g in feasibility.gates)
        patch = {
            "placement:place.timing_objective_lane": "timing_slew_cap",
            "placement:place.timing_sizing_action": "up",
            "placement:place.routability_opt_flag": 1,
        }
        _add(
            3 if blocking_drv else 5,
            0,
            code="tdrc.slew_cap_violation",
            title=("Blocking" if blocking_drv else "Advisory") + " electrical DRV cleanup",
            summary=(
                f"Signoff STA reports {tdrc} electrical DRV violation(s); enable slew/cap-aware "
                "placement sizing to repair high-fanout and long-net slews."
            ),
            rerun_from=StepEnum.PLACEMENT.value,
            recipe="drv_slew_9t",
            patch=patch,
            impact=(
                "May reduce transition and capacitance violations. Recheck fanout, "
                "setup and hold after sizing."
            ),
            guardrails=[
                "Monitor std_ut after upsizing so density does not cross the watch threshold.",
            ],
            escalation="Trace remaining violations to their drivers and pin loads.",
            confidence="MEDIUM",
        )

    # --- P4: Setup / Fmax shortfall -----------
    setup_failed = bool(
        {"GATE_SETUP_SLACK", "GATE_SETUP_NVP"} & failed_gate_ids
        or (setup_wns is not None and setup_wns < 0.0)
    )
    if setup_failed:
        setup_cause = classify_setup_root_cause(inputs, bundle, path_anatomy)
        wns_str = f"{setup_wns:.3f} ns" if setup_wns is not None else "negative"
        # Diagnose I/O budgets without emitting an edit to constraints.
        if setup_cause == "setup.caused_by_hold_bloat" and hold_margin is not None:
            patch = {"timing_opt.hold_margin": 0.05}
            _add(
                4,
                0,
                code=setup_cause,
                title="Setup recovery by trimming excessive hold margin",
                summary=(
                    f"Setup shortfall is mild ({wns_str}) while hold slack is abundant "
                    f"(+{hold_wns:.3f} ns) under "
                    f"hold_margin={hold_margin:g}. "
                    "test a smaller margin and recheck hold."
                ),
                rerun_from=StepEnum.ROUTING.value,
                recipe="hold_trim_9t",
                patch=patch,
                impact="Compare measured setup, hold and cell area under the same constraints.",
                guardrails=[
                    "Re-verify hold across all corners (target hold WNS >= +0.03 ns).",
                ],
                escalation="Check skew and the remaining setup paths before another trial.",
                confidence="HIGH",
            )
        elif setup_cause == "setup.rtl_logic_depth_bound":
            assert path_anatomy is not None
            achievable_note = ""
            if tclk and setup_wns is not None and (tclk - setup_wns) > 0:
                achievable_mhz = 1000.0 / (tclk - setup_wns)
                achievable_note = (
                    f" (achievable Fmax ~{achievable_mhz:.1f} MHz without RTL changes)"
                )
            patch = {"synthesis.strategy": "DELAY 6"}
            _add(
                4,
                0,
                code=setup_cause,
                title="Logic-depth bound setup path (RTL pipelining recommended)",
                summary=(
                    f"Worst setup path ({wns_str}) has {path_anatomy.logic_levels} logic levels "
                    f"with {path_anatomy.cell_delay_pct:.2f}% cell delay on a clean layout "
                    f"(0 DRC, low density){achievable_note}. Backend knob tuning has limited "
                    "leverage. Check the RTL critical path while keeping the target frequency."
                ),
                rerun_from="synthesis",
                recipe="rtl_pipeline_or_delay6",
                patch=patch,
                impact=(
                    "Tries deeper delay-focused ABC mapping; full closure likely "
                    "requires RTL pipelining."
                ),
                guardrails=[
                    (
                        "Do not burn iterations sweeping placement/routing density "
                        "on a clean logic-dominated path."
                    ),
                ],
                escalation=(
                    "Add a pipeline register stage along the failing start->end cone in RTL."
                ),
                confidence="HIGH",
            )
        # Physical and DRV cases already have a prescription of their own.
        elif setup_cause == "setup.timing_shortfall":
            _add(
                4,
                0,
                code=setup_cause,
                title="Inspect setup paths before selecting a repair",
                summary=(
                    f"Signoff setup slack is {wns_str}. Check the worst corner, clock skew, "
                    "logic depth and interconnect delay."
                ),
                rerun_from=None,
                recipe="inspect_setup_paths",
                patch={},
                impact="Distinguish a path delay problem from a clock or constraint issue.",
                guardrails=["Keep the outline, clock target and hold constraints fixed."],
            )

    # --- P5: Area / Power / Robustness optimization --------------------------
    lvt_slack_rich = bool(
        getattr(inputs, "lvt_active", False)
        and setup_wns is not None
        and tclk is not None
        and tclk > 0
        and setup_wns >= 0.10 * tclk
    )
    cts_fanout = current["cts.max_fanout"]
    reclaim_strategy = inputs.profile == "low_power" and lvt_slack_rich
    reclaim_cts = (
        (inputs.profile == "low_power" or lvt_slack_rich)
        and type(cts_fanout) is int
        and 0 < cts_fanout < 16
    )
    power_trial = (
        feasibility.status == "PASS"
        and setup_wns is not None
        and setup_wns > 0
        and (reclaim_strategy or reclaim_cts)
    )
    if power_trial:
        patch = {}
        if reclaim_cts:
            patch["cts.max_fanout"] = 16
        if reclaim_strategy:
            patch["synthesis.strategy"] = "AREA 2"
        rerun = "synthesis" if "synthesis.strategy" in patch else "cts"
        _add(
            5,
            0,
            code="power.over_provisioned_vt_or_cts",
            title="Reclaim dynamic/leakage power from over-provisioned VT or CTS",
            summary=(
                "Positive timing headroom allows relaxing aggressive CTS fanout or LVT usage "
                "to reduce dynamic and leakage power."
            ),
            rerun_from=rerun,
            recipe="low_power_reclaim",
            patch=patch,
            impact=(
                "Reduces clock-tree buffer count and leakage power while preserving positive slack."
            ),
            guardrails=["Re-verify setup and hold STA across all signoff corners."],
            confidence="MEDIUM",
        )

    # --- P6: Over-provisioned timing opportunity -----------------------------
    if (
        feasibility.status == "PASS"
        and not (power_trial and lvt_slack_rich)
        and not setup_failed
        and setup_wns is not None
        and tclk is not None
        and tclk > 0
        and setup_wns > inputs.calibration.over_provision_fraction * tclk
    ):
        patch = {"synthesis.strategy": "AREA 2"}
        _add(
            6,
            0,
            code="timing.over_provisioned",
            title="Reclaim area and power from excess timing margin",
            summary=(
                f"Setup margin (+{setup_wns:.3f} ns) exceeds the over-provisioning threshold "
                f"({inputs.calibration.over_provision_fraction * tclk:.3f} ns); downsize cells "
                "or switch to AREA 2 / HVT to save area and power."
            ),
            rerun_from="synthesis",
            recipe="area_power_reclaim",
            patch=patch,
            impact="Compare active cell area, power and timing after remapping.",
            guardrails=[
                "Confirm timing remains closed across all corners after downsizing.",
                "Only use AREA 2 when the design is not congestion-limited.",
            ],
            confidence="MEDIUM",
        )

    raw.sort(key=lambda item: (item[0], item[1], item[2].root_cause_code))
    ranked: list[ActionablePrescription] = []
    for _, _, item in raw:
        if item.param_patch and any(
            prior.rerun_from_step == item.rerun_from_step and prior.param_patch == item.param_patch
            for prior in ranked
        ):
            continue
        ranked.append(replace(item, priority_rank=len(ranked) + 1))
    return ranked
