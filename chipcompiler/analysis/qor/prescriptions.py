"""7-level physical root-cause triage and actionable prescriptions (V5).

Strict physical priority ordering (P0..P6):
  P0 (0): Area infeasible / legalization or placement failure / MPC66 tiny overflow
  P1 (1): Physical DRC / LVS / Antenna / LEC / Congestion cliff
  P2 (2): Residual Hold violation
  P3 (3): Blocking electrical TDRC (max_transition / max_capacitance / max_fanout)
  P4 (4): Setup / Fmax shortfall
  P5 (5): Advisory DRV / Area / Power / Robustness optimization
  P6 (6): Over-provisioned timing opportunity
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from typing import Any

from chipcompiler.analysis.qor.models import ActionablePrescription, CriticalPathAnatomy
from chipcompiler.analysis.qor.priors import PriorsOverlay

_INCOMPLETE_STATES = frozenset({"Incomplete", "Failed", "Error"})
_PNR_FLOW_STEPS = (
    "pre_floorplan",
    "post_floorplan",
    "placement",
    "cts",
    "legalization",
    "timing_optimization",
    "routing",
)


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


def current_std_ut(inputs, bundle) -> float | None:
    """Best available standard-cell utilization reading."""
    val = inputs.value("effective_std_cell_utilization")
    if val is not None:
        return val
    traj = getattr(inputs, "stage_trajectory", None)
    if traj is not None:
        for point in reversed(traj.points):
            if point.std_ut is not None:
                return point.std_ut
    if bundle.std_cell_utilization is not None:
        return bundle.std_cell_utilization
    return inputs.value("core_utilization")


def _adaptive_core_util(inputs, std_ut: float | None, *, default: float = 0.42) -> float:
    """Compute a conservative lower core_util target without going below 0.35."""
    current_param = getattr(inputs, "current_core_util_param", None)
    if current_param is not None:
        if std_ut is not None and std_ut >= 0.88:
            return round(max(0.38, min(default, current_param - 0.12)), 2)
        if std_ut is not None and std_ut >= 0.80:
            return round(max(0.40, min(default, current_param - 0.08)), 2)
        return round(max(0.38, min(default, current_param - 0.05)), 2)
    if std_ut is not None and std_ut >= 0.88:
        return min(default, 0.42)
    return default


def _tdrc_total(inputs) -> int:
    total = 0
    for key in (
        "sta_max_transition_violation_count",
        "sta_max_capacitance_violation_count",
        "sta_max_fanout_violation_count",
    ):
        val = inputs.value(key)
        if val is not None and val > 0:
            total += int(round(val))
    return total


def classify_setup_root_cause(
    inputs,
    bundle,
    anatomy: CriticalPathAnatomy | None = None,
) -> str:
    """Identify setup hypotheses from the measured path and routing evidence."""
    std_ut = current_std_ut(inputs, bundle)
    drc = inputs.value("drc_count") or 0
    routed_inf = bundle.i_total if bundle.i_total is not None else bundle.i_signal
    setup_wns = inputs.value("sta_setup_wns")
    hold_wns = inputs.value("sta_hold_wns")
    hold_margin = getattr(inputs, "current_hold_margin", 0.10)
    tdrc = _tdrc_total(inputs)
    drv_penalty = bundle.drv_penalty or 0.0
    path_anatomy = (
        anatomy if anatomy is not None else getattr(inputs, "critical_path_anatomy", None)
    )

    if path_anatomy is not None and path_anatomy.bottleneck_class == "io_constrained":
        return "setup.io_constraints"

    if (
        (
            not bundle.post_route
            and inputs.step_state("routing") != "Success"
            and std_ut is not None
            and std_ut >= 0.85
        )
        or drc > 0
        or (routed_inf is not None and routed_inf > 1.55)
    ):
        return "setup.caused_by_congestion"

    if (
        setup_wns is not None
        and -0.5 <= setup_wns < 0.0
        and hold_wns is not None
        and hold_wns >= 0.08
        and hold_margin >= 0.08
    ):
        return "setup.caused_by_hold_bloat"

    if tdrc > 50 or drv_penalty >= 0.12:
        return "setup.caused_by_drv_slew"

    if (
        path_anatomy is not None
        and path_anatomy.bottleneck_class == "logic_dominated"
        and (std_ut is None or std_ut < 0.78)
        and drc == 0
    ):
        return "setup.rtl_logic_depth_bound"

    return "setup.timing_shortfall"


def detect_p0_area_failure(inputs, bundle) -> tuple[str, str] | None:
    """Return ``(root_cause_code, failed_step)`` when an early PNR step failed."""
    priors = getattr(inputs, "priors", None) or PriorsOverlay()
    failed_pnr = next(
        (step for step in _PNR_FLOW_STEPS if inputs.step_state(step) in _INCOMPLETE_STATES),
        None,
    )
    if failed_pnr is None:
        return None
    synth_cells = inputs.value("synthesis_cell_count")
    if (
        getattr(inputs, "is_mpc66", False)
        and synth_cells is not None
        and synth_cells < priors.mpc66_max_cells
    ):
        return "area.mpc66_io_overhead", failed_pnr
    return "area.infeasible", failed_pnr


def build_prescriptions(
    feasibility,
    dimensions,
    bundle,
    inputs,
    *,
    anatomy: CriticalPathAnatomy | None = None,
) -> list[ActionablePrescription]:
    """Build strictly prioritized (P0..P6), parameter-validated prescriptions."""
    priors = getattr(inputs, "priors", None) or PriorsOverlay()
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
    tdrc = _tdrc_total(inputs)
    tclk = inputs.tclk_ns
    synth_cells = inputs.value("synthesis_cell_count")

    raw: list[tuple[int, int, ActionablePrescription]] = []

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

    # --- P0: Area infeasible / legalization failure / MPC66 tiny overflow ----
    p0 = detect_p0_area_failure(inputs, bundle)
    if p0 is not None:
        p0_code, failed_step = p0
        if p0_code == "area.mpc66_io_overhead":
            target_util = min(0.25, priors.mpc66_max_recommended_core_util)
            patch: dict[str, Any] = {
                "floorplan.core_util": target_util,
                "placement:place.cell_padding_sites": 0,
            }
            _add(
                0,
                0,
                code="area.mpc66_io_overhead",
                title="MPC66 tiny-design IO overhead overflow",
                summary=(
                    f"Step '{failed_step}' failed on a tiny MPC66 design ({int(synth_cells or 0)} "
                    f"synth cells < {priors.mpc66_max_cells}); MPC66 IO overhead adds "
                    f"~{priors.mpc66_io_cell_equivalent} cell equivalents."
                ),
                rerun_from="pre_floorplan",
                recipe="mpc66_tiny_floorplan",
                patch=patch,
                impact=(
                    "Restores legal core utilization below 0.70 so placement and "
                    "legalization succeed."
                ),
                guardrails=[
                    (
                        f"Keep floorplan.core_util <= {target_util} on MPC66 designs "
                        f"under {priors.mpc66_max_cells} cells."
                    ),
                    "Keep placement:place.cell_padding_sites=0 to prevent extra density inflation.",
                ],
                escalation="If placement still overflows, lower floorplan.core_util to 0.15.",
                confidence="HIGH",
            )
        else:
            target_util = _adaptive_core_util(inputs, std_ut, default=0.45)
            patch = {
                "floorplan.core_util": target_util,
                "placement:place.cell_padding_sites": 0,
            }
            _add(
                0,
                0,
                code="area.infeasible",
                title=f"Early physical step failure ({failed_step})",
                summary=(
                    f"PNR step '{failed_step}' ended incomplete/failed; expand floorplan headroom "
                    "and remove placement padding before retrying."
                ),
                rerun_from="pre_floorplan",
                recipe="density_relief_9t",
                patch=patch,
                impact="Provides density headroom for legalization and downstream sizing.",
                guardrails=[
                    (
                        "Do NOT switch synthesis.strategy to AREA 2 or BALANCE 2 "
                        "to fix placement overflow."
                    ),
                ],
                escalation=(
                    "Inspect step log for non-density errors if failure persists at core_util=0.40."
                ),
                confidence="HIGH",
            )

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

    has_phys_fail = bool(
        {"GATE_DRC", "GATE_LVS", "GATE_ANTENNA"} & failed_gate_ids or route_dr > 0 or route_la > 0
    )
    # Density alone is a pre-route risk. Once routed, use the physical results.
    in_congestion_cliff = bool(
        (
            not bundle.post_route
            and inputs.step_state("routing") != "Success"
            and std_ut is not None
            and std_ut >= priors.watch_std_ut
        )
        or drc >= 10
        or lvs > 0
        or route_dr >= 10
        or route_la > 0
    )
    if has_phys_fail or in_congestion_cliff:
        target_util = _adaptive_core_util(
            inputs, std_ut, default=0.42 if in_congestion_cliff else 0.50
        )
        patch = {
            "floorplan.core_util": target_util,
            "placement:place.routability_opt_flag": 1,
            "placement:place.timing_objective_lane": "timing_slew_cap",
        }
        code = "physical.congestion_cliff" if in_congestion_cliff else "physical.drc_lvs"
        detail_bits = []
        if drc > 0:
            detail_bits.append(f"DRC={int(drc)}")
        if lvs > 0:
            detail_bits.append(f"LVS={int(lvs)}")
        if ant > 0:
            detail_bits.append(f"Antenna={int(ant)}")
        if std_ut is not None:
            detail_bits.append(f"std_ut={std_ut:.3f}")
        _add(
            1,
            1,
            code=code,
            title="Physical signoff / congestion cliff relief"
            if in_congestion_cliff
            else "Physical DRC/LVS/Antenna cleanup",
            summary=(
                f"Active physical bottleneck ({', '.join(detail_bits) or 'routing congestion'}); "
                "lower core utilization and enable routability-driven placement."
            ),
            rerun_from="pre_floorplan",
            recipe="congestion_9t",
            patch=patch,
            impact=(
                "Drops post-sizing std_ut below the 0.846 watch line and clears "
                "routing-induced DRC/LVS."
            ),
            guardrails=[
                (
                    "Never switch synthesis.strategy to AREA 2 or BALANCE 2 to fix "
                    "congestion (increases std_ut and hurts Fmax)."
                ),
                "Keep placement:place.routability_opt_flag as integer 1.",
            ],
            escalation=(
                "If DRC persists, step floorplan.core_util down by another 0.05 "
                "(to 0.38) and check macro halos."
            ),
            confidence="HIGH" if in_congestion_cliff else "MEDIUM",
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
        rerun_step = "cts" if (skew_high or severe_hold) else "timing_optimization"
        patch = (
            {"cts.skew_bound": "0.05", "timing_opt.hold_margin": 0.14}
            if rerun_step == "cts"
            else {"timing_opt.hold_margin": 0.14}
        )
        hold_str = f"{hold_wns:.3f} ns" if hold_wns is not None else "negative"
        _add(
            2,
            0,
            code="hold.violation",
            title="Residual hold timing closure",
            summary=(
                f"Signoff hold slack is {hold_str}; tighten clock skew bound and increase "
                "sizer hold margin to close hold across all corners."
            ),
            rerun_from=rerun_step,
            recipe="hold_closure_9t",
            patch=patch,
            impact="Closes hold violations while preserving clean setup margin.",
            guardrails=[
                (
                    "Never reduce floorplan.core_util to fix Hold violations; "
                    "Hold depends on CTS skew and timing_opt.hold_margin."
                ),
                "Keep cts.skew_bound as a string (e.g. '0.05').",
            ],
            escalation=(
                "If hold remains negative after timing_opt.hold_margin=0.14, "
                "rerun from cts with cts.skew_bound='0.05'."
            ),
            confidence="HIGH",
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
            rerun_from="placement",
            recipe="drv_slew_9t",
            patch=patch,
            impact=(
                "May reduce transition and capacitance violations. Recheck fanout, "
                "setup and hold after sizing."
            ),
            guardrails=[
                "Monitor std_ut after upsizing so density does not cross the watch threshold.",
            ],
            escalation=(
                "If TDRC remains > 50, expand floorplan headroom slightly "
                "(core_util -0.05) from pre_floorplan."
            ),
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
        if setup_cause == "setup.io_constraints":
            _add(
                4,
                0,
                code=setup_cause,
                title="Check I/O timing constraints",
                summary=(
                    f"The worst setup path ({wns_str}) is I/O constrained. "
                    "Check its clock and external delay budget."
                ),
                rerun_from=None,
                recipe="inspect_io_constraints",
                patch={},
                impact="Separates external timing budget from internal data-path delay.",
                guardrails=["Keep the agreed I/O constraints fixed during physical tuning."],
            )
        elif setup_cause == "setup.caused_by_congestion":
            target_util = _adaptive_core_util(inputs, std_ut, default=0.45)
            patch = {
                "floorplan.core_util": target_util,
                "placement:place.routability_opt_flag": 1,
                "placement:place.timing_objective_lane": "timing_slew_cap",
            }
            _add(
                4,
                0,
                code=setup_cause,
                title="Setup recovery via congestion relief",
                summary=(
                    f"Setup slack ({wns_str}) is coupled with elevated routing density/DRC "
                    f"(std_ut={std_ut:.3f}, DRC={int(drc)}); relieve congestion first."
                    if std_ut is not None
                    else f"Setup slack ({wns_str}) is coupled with physical routing congestion/DRC."
                ),
                rerun_from="pre_floorplan",
                recipe="congestion_9t",
                patch=patch,
                impact="Removes routing detours that inflate critical-path wire delay.",
                guardrails=[
                    "Never switch synthesis.strategy to AREA 2 or BALANCE 2 to relieve congestion.",
                ],
                escalation=(
                    "Once DRC=0 and std_ut < 0.80, apply timing_9t if setup slack remains negative."
                ),
                confidence="HIGH",
            )
        elif setup_cause == "setup.caused_by_hold_bloat":
            patch = {"timing_opt.hold_margin": 0.05}
            _add(
                4,
                0,
                code=setup_cause,
                title="Setup recovery by trimming excessive hold margin",
                summary=(
                    f"Setup shortfall is mild ({wns_str}) while hold slack is abundant "
                    f"(+{hold_wns:.3f} ns) under "
                    f"hold_margin={getattr(inputs, 'current_hold_margin', 0.10):g}; "
                    "trimming hold_margin to 0.05 recovers setup without breaking hold."
                ),
                rerun_from="timing_optimization",
                recipe="hold_trim_9t",
                patch=patch,
                impact=(
                    "+3% to +5.5% Fmax recovery and -2% to -3% std-cell area (R1 empirical prior)."
                ),
                guardrails=[
                    "Re-verify hold across all corners (target hold WNS >= +0.03 ns).",
                ],
                escalation=(
                    "If residual setup stays negative, rerun from cts with cts.skew_bound='0.06'."
                ),
                confidence="HIGH",
            )
        elif setup_cause == "setup.caused_by_drv_slew":
            patch = {
                "placement:place.timing_objective_lane": "timing_slew_cap",
                "placement:place.timing_sizing_action": "up",
                "placement:place.routability_opt_flag": 1,
            }
            _add(
                4,
                0,
                code=setup_cause,
                title="Setup recovery via slew/DRV repair",
                summary=(
                    f"Setup slack ({wns_str}) coincides with significant DRV/slew degradation "
                    f"(TDRC={tdrc}); prioritize slew-aware upsizing during placement."
                ),
                rerun_from="placement",
                recipe="drv_slew_9t",
                patch=patch,
                impact=(
                    "Cuts transition-induced gate delay on critical paths and "
                    "repairs DRV violations."
                ),
                guardrails=[
                    "Verify std_ut remains below the watch threshold after upsizing.",
                ],
                escalation=(
                    "If setup still fails after DRV cleanup, switch to timing_9t "
                    "from pre_floorplan."
                ),
                confidence="MEDIUM",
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
                    f"with {path_anatomy.cell_delay_pct:.0%} cell delay on a clean layout "
                    f"(0 DRC, low density){achievable_note}. Backend knob tuning has limited "
                    "leverage; pipeline the RTL critical path or relax target frequency."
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
        else:
            patch = {
                "floorplan.core_util": 0.55,
                "placement:place.target_density": 0.65,
                "timing_opt.hold_margin": 0.05,
                "cts.skew_bound": "0.06",
                "route.RT.-enable_timing": "1",
            }
            _add(
                4,
                0,
                code="setup.timing_shortfall",
                title="Setup timing closure (timing_9t recipe)",
                summary=(
                    f"Signoff setup slack is {wns_str}; apply the ICS55 9T timing-closure recipe "
                    "with timing-driven routing enabled."
                ),
                rerun_from="pre_floorplan",
                recipe="timing_9t",
                patch=patch,
                impact=(
                    "Improves setup Fmax through tighter CTS skew, trimmed hold bloat, "
                    "and timing-driven routing."
                ),
                guardrails=[
                    "Keep cts.skew_bound ('0.06') and route.RT.-enable_timing ('1') as strings.",
                    "Do not push floorplan.core_util above 0.65 on congested designs.",
                ],
                escalation=(
                    "Round 2 escalation: rerun from synthesis with "
                    "--set synthesis.strategy='DELAY 6'."
                ),
                confidence="MEDIUM",
            )

    # --- P5: Area / Power / Robustness optimization --------------------------
    lvt_slack_rich = bool(
        getattr(inputs, "lvt_active", False)
        and setup_wns is not None
        and tclk is not None
        and tclk > 0
        and setup_wns >= 0.10 * tclk
    )
    cts_fanout = getattr(inputs, "current_cts_max_fanout", None)
    low_power_over_cts = bool(
        inputs.profile == "low_power" and cts_fanout is not None and cts_fanout < 12
    )
    if lvt_slack_rich or low_power_over_cts:
        patch = {}
        if low_power_over_cts:
            patch["cts.max_fanout"] = 16
        if inputs.profile == "low_power" and lvt_slack_rich:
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
            patch=patch or {"cts.max_fanout": 16},
            impact=(
                "Reduces clock-tree buffer count and leakage power while preserving positive slack."
            ),
            guardrails=["Re-verify setup and hold STA across all signoff corners."],
            confidence="MEDIUM",
        )

    # --- P6: Over-provisioned timing opportunity -----------------------------
    if (
        not setup_failed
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
            impact=(
                "-12% to -18% area and power reduction (R1 empirical prior) "
                "while staying timing-clean."
            ),
            guardrails=[
                "Confirm timing remains closed across all corners after downsizing.",
                "Only use AREA 2 when the design is not congestion-limited.",
            ],
            confidence="MEDIUM",
        )

    raw.sort(key=lambda item: (item[0], item[1], item[2].root_cause_code))
    return [
        ActionablePrescription(
            priority_rank=rank,
            priority_tier=item.priority_tier,
            root_cause_code=item.root_cause_code,
            title=item.title,
            summary=item.summary,
            rerun_from_step=item.rerun_from_step,
            recommended_recipe=item.recommended_recipe,
            param_patch=item.param_patch,
            cli_command=item.cli_command,
            expected_impact=item.expected_impact,
            guardrails=item.guardrails,
            escalation=item.escalation,
            confidence=item.confidence,
        )
        for rank, (_, _, item) in enumerate(raw, start=1)
    ]
