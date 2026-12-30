"""The authoritative physical signoff gates (spec §10), including the STA DRV gates.

Gate evaluation distinguishes a physical failure from missing evidence:
a missing report or corner never becomes PHYSICAL_FAIL. Reduction is
decided by blocking gates (``blocks_tapeout=True``): any failed blocking
gate vetoes everything; corrupt blocking evidence yields UNKNOWN; omitted
blocking verification yields NOT_VERIFIED; advisory gates
(``blocks_tapeout=False``) surface findings in ``Feasibility.gates``
without triggering PHYSICAL_FAIL or vetoing the composite score.
"""

from chipcompiler.analysis.qor.gate_catalog import WORKSPACE_GATES, WorkspaceGateSpec
from chipcompiler.analysis.qor.metric_registry import clamped_wns
from chipcompiler.analysis.qor.models import Feasibility, FeasibilityGate, SlackView
from chipcompiler.data.types import StateEnum

_PHYSICAL_FAIL = "PHYSICAL_FAIL"
_UNKNOWN = "UNKNOWN"
_NOT_VERIFIED = "NOT_VERIFIED"
_PASS = "PASS"

# Aggregate STA slacks are written rounded to 3 decimals; allow that much.
_AGGREGATE_WS_TOLERANCE_NS = 1.5e-3


def corner_slack_check(inputs, metric_id: str, nvp_metric: str | None, ws: float):
    """Cross-check an aggregate STA slack against the per-corner summaries.

    Returns ``(corner_ws, reason)``. ``corner_ws`` is the worst per-corner
    slack, or None when no per-corner data exists (the aggregate alone then
    decides). ``reason`` is set when the
    per-corner evidence is incomplete or disagrees with the aggregate.
    """
    is_setup = metric_id.startswith("sta_setup")
    kind = "setup" if is_setup else "hold"
    loaded = [
        (corner.setup_ws if is_setup else corner.hold_ws, corner.corner)
        for corner in inputs.corners
        if (corner.setup_ws if is_setup else corner.hold_ws) is not None
    ]
    expected = inputs.sta_expected_corners
    if not loaded:
        if getattr(inputs, "sta_corner_parse_failures", 0) > 0:
            return None, f"no valid per-corner {kind} summary could be parsed"
        # No per-corner evidence at all (legacy or aggregate-only workspace):
        # the aggregate alone decides, as before.
        return None, None
    corner_ws, corner = min(loaded)
    reason = None
    if expected is not None and len(loaded) < expected:
        reason = (
            f"only {len(loaded)} of {int(expected)} expected corners have a valid {kind} summary"
        )
    elif abs(corner_ws - ws) > _AGGREGATE_WS_TOLERANCE_NS:
        reason = (
            f"aggregate {metric_id}={ws:g} disagrees with worst per-corner {kind} "
            f"slack {corner_ws:g} ({corner})"
        )
    elif nvp_metric:
        nvp = inputs.value(nvp_metric)
        if nvp is not None:
            counts = [c.setup_nvp if is_setup else c.hold_nvp for c in inputs.corners]
            valid_counts = [count for count in counts if count is not None]
            if len(valid_counts) == len(inputs.corners) and sum(valid_counts) != int(nvp):
                reason = (
                    f"aggregate {nvp_metric}={int(nvp)} disagrees with per-corner "
                    f"total {sum(valid_counts)}"
                )
    return corner_ws, reason


def _slack_gate(spec: WorkspaceGateSpec, inputs) -> FeasibilityGate:
    state = inputs.step_state(spec.step)
    ws = inputs.value(spec.metric_id)
    worst_corner_record = (
        inputs.metrics.get("sta_worst_setup_corner")
        if spec.metric_id.startswith("sta_setup")
        else None
    )
    if state != StateEnum.Success.value:
        return FeasibilityGate(
            id=spec.id,
            stage=spec.stage,
            state="unavailable",
            predicate=f"{spec.metric_id} >= 0.0",
            blocks_tapeout=spec.blocks_tapeout,
            metrics=[spec.metric_id],
            availability="not_verified",
        )
    if ws is None:
        return FeasibilityGate(
            id=spec.id,
            stage=spec.stage,
            state="unavailable",
            predicate=f"{spec.metric_id} >= 0.0",
            blocks_tapeout=spec.blocks_tapeout,
            metrics=[spec.metric_id],
            availability="corrupt",
        )
    corner_ws, reason = corner_slack_check(inputs, spec.metric_id, spec.nvp_metric, ws)
    if corner_ws is not None:
        ws = min(ws, corner_ws)  # the worst corner decides
    if ws >= 0.0 and reason is not None:
        return FeasibilityGate(
            id=spec.id,
            stage=spec.stage,
            state="unavailable",
            predicate=f"{spec.metric_id} >= 0.0",
            blocks_tapeout=spec.blocks_tapeout,
            metrics=[spec.metric_id],
            availability="corrupt",
            reason=reason,
        )
    tns = inputs.value(spec.tns_metric) if spec.tns_metric else None
    nvp_value = inputs.value(spec.nvp_metric) if spec.nvp_metric else None
    slack = SlackView(
        ws_ns=ws,
        wns_ns=clamped_wns(ws),
        tns_ns=tns,
        nvp=int(nvp_value) if nvp_value is not None else None,
        worst_corner=worst_corner_record.value if worst_corner_record is not None else None,
    )
    return FeasibilityGate(
        id=spec.id,
        stage=spec.stage,
        state="passed" if ws >= 0.0 else "failed",
        predicate=f"{spec.metric_id} >= 0.0",
        blocks_tapeout=spec.blocks_tapeout,
        metrics=[spec.metric_id],
        reason=reason,
        timing_slack=slack,
    )


def _count_gate(spec: WorkspaceGateSpec, inputs) -> FeasibilityGate:
    state = inputs.step_state(spec.step)
    predicate = " and ".join(
        [*(f"{metric_id} > 0" for metric_id in spec.coverage_metrics), f"{spec.metric_id} == 0"]
    )
    gate_metrics = [spec.metric_id, *spec.coverage_metrics]
    if state != StateEnum.Success.value:
        return FeasibilityGate(
            id=spec.id,
            stage=spec.stage,
            state="unavailable",
            predicate=f"{spec.metric_id} == 0",
            blocks_tapeout=spec.blocks_tapeout,
            metrics=[spec.metric_id],
            availability="not_verified",
        )
    value = inputs.value(spec.metric_id)
    if value is None:
        return FeasibilityGate(
            id=spec.id,
            stage=spec.stage,
            state="unavailable",
            predicate=f"{spec.metric_id} == 0",
            blocks_tapeout=spec.blocks_tapeout,
            metrics=[spec.metric_id],
            availability=(
                "not_verified"
                if spec.metric_id in inputs.unverified_metrics
                and all(inputs.value(key) is not None for key in spec.coverage_metrics)
                else "corrupt"
            ),
        )
    if value != 0:
        return FeasibilityGate(
            id=spec.id,
            stage=spec.stage,
            state="failed",
            predicate=predicate,
            blocks_tapeout=spec.blocks_tapeout,
            metrics=gate_metrics,
        )
    for coverage_metric in spec.coverage_metrics:
        covered = inputs.value(coverage_metric)
        if covered is None:
            return FeasibilityGate(
                id=spec.id,
                stage=spec.stage,
                state="unavailable",
                predicate=predicate,
                blocks_tapeout=spec.blocks_tapeout,
                metrics=gate_metrics,
                availability="corrupt",
            )
        if covered <= 0:
            # The check ran but analysed nothing (no rules / no gate areas):
            # a zero count is not evidence, so the gate cannot pass.
            return FeasibilityGate(
                id=spec.id,
                stage=spec.stage,
                state="unavailable",
                predicate=predicate,
                blocks_tapeout=spec.blocks_tapeout,
                metrics=gate_metrics,
                availability="not_verified",
            )
    return FeasibilityGate(
        id=spec.id,
        stage=spec.stage,
        state="passed",
        predicate=predicate,
        blocks_tapeout=spec.blocks_tapeout,
        metrics=gate_metrics,
    )


def _lec_gate(spec: WorkspaceGateSpec, inputs) -> FeasibilityGate:
    state = inputs.step_state(spec.step)
    predicate = "lec_status == 'proven'"
    if state != StateEnum.Success.value:
        return FeasibilityGate(
            id=spec.id,
            stage=spec.stage,
            state="unavailable",
            predicate=predicate,
            blocks_tapeout=spec.blocks_tapeout,
            metrics=[],
            availability="not_verified",
        )
    lec_status = getattr(inputs, "lec_status", None)
    lec_reason = getattr(inputs, "lec_reason", None)
    if lec_status == "proven":
        return FeasibilityGate(
            id=spec.id,
            stage=spec.stage,
            state="passed",
            predicate=predicate,
            blocks_tapeout=spec.blocks_tapeout,
            metrics=[],
        )
    if lec_status in ("not_equivalent", "failed", "falsified", "incomplete", "stale"):
        return FeasibilityGate(
            id=spec.id,
            stage=spec.stage,
            state="failed",
            predicate=predicate,
            blocks_tapeout=spec.blocks_tapeout,
            metrics=[],
            reason=lec_reason or f"post_route_lec status is {lec_status!r}",
        )
    return FeasibilityGate(
        id=spec.id,
        stage=spec.stage,
        state="unavailable",
        predicate=predicate,
        blocks_tapeout=spec.blocks_tapeout,
        metrics=[],
        availability="corrupt",
        reason=lec_reason or "post_route_lec result is missing or unparseable",
    )


def _should_include_gate(spec: WorkspaceGateSpec, inputs) -> bool:
    if not spec.only_if_in_flow:
        return True
    state = inputs.step_state(spec.step)
    if state is None:
        return False
    if spec.id == "GATE_LEC":
        skipped_steps = getattr(inputs, "skipped_steps", ())
        if state == StateEnum.Skipped.value or spec.step in skipped_steps:
            return False
    return True


def _gate_slack_ws(
    gates: list[FeasibilityGate], gate_id: str, inputs, metric_id: str
) -> float | None:
    for gate in gates:
        if (
            gate.id == gate_id
            and gate.timing_slack is not None
            and gate.timing_slack.ws_ns is not None
        ):
            return gate.timing_slack.ws_ns
    return inputs.value(metric_id)


def _build_closure_gap(
    failure_domain: str,
    blocking_gates: list[FeasibilityGate],
    inputs,
) -> str | None:
    if failure_domain == "none":
        return None
    failed_ids = {gate.id for gate in blocking_gates if gate.state == "failed"}
    drc = inputs.value("drc_count")
    lvs = inputs.value("lvs_count")
    ant = inputs.value("antenna_violation_count")
    harden = inputs.value("harden_artifact_missing_count")
    setup_ws = _gate_slack_ws(blocking_gates, "GATE_SETUP_SLACK", inputs, "sta_setup_wns")
    hold_ws = _gate_slack_ws(blocking_gates, "GATE_HOLD_SLACK", inputs, "sta_hold_wns")
    setup_nvp = inputs.value("sta_setup_violation_count")
    hold_nvp = inputs.value("sta_hold_violation_count")

    if failure_domain == "timing_only":
        parts = []
        if setup_ws is not None and setup_ws < 0:
            parts.append(f"Setup {setup_ws:.3f} ns")
        elif "GATE_SETUP_NVP" in failed_ids:
            count = int(setup_nvp) if setup_nvp is not None else 0
            parts.append(f"Setup NVP {count}")
        if hold_ws is not None and hold_ws < 0:
            parts.append(f"Hold {hold_ws:.3f} ns")
        elif "GATE_HOLD_NVP" in failed_ids:
            count = int(hold_nvp) if hold_nvp is not None else 0
            parts.append(f"Hold NVP {count}")
        clean_phys = []
        if drc == 0:
            clean_phys.append("0 DRC")
        if lvs == 0:
            clean_phys.append("0 LVS")
        suffix = f" ({', '.join(clean_phys)})" if clean_phys else ""
        return (", ".join(parts) or "Timing violation") + suffix

    if failure_domain == "physical_only":
        parts = []
        if "GATE_DRC" in failed_ids and drc is not None:
            n = int(drc)
            parts.append(f"{n} DRC violation{'s' if n != 1 else ''}")
        if "GATE_LVS" in failed_ids and lvs is not None:
            n = int(lvs)
            parts.append(f"{n} LVS violation{'s' if n != 1 else ''}")
        if "GATE_ANTENNA" in failed_ids and ant is not None:
            n = int(ant)
            parts.append(f"{n} Antenna violation{'s' if n != 1 else ''}")
        if "GATE_LEC" in failed_ids:
            parts.append("LEC failed")
        suffix = f" (+{setup_ws:.3f} ns setup)" if setup_ws is not None and setup_ws >= 0 else ""
        return (", ".join(parts) or "Physical violation") + suffix

    if failure_domain == "artifacts_only":
        if inputs.missing_macro_gds:
            return inputs.missing_macro_gds
        if harden is not None:
            n = int(harden)
            return f"{n} missing harden artifact{'s' if n != 1 else ''}"
        return "Harden artifacts missing"

    # physical_and_timing
    parts = []
    if "GATE_DRC" in failed_ids and drc is not None:
        parts.append(f"DRC {int(drc)}")
    if "GATE_LVS" in failed_ids and lvs is not None:
        parts.append(f"LVS {int(lvs)}")
    if "GATE_ANTENNA" in failed_ids and ant is not None:
        parts.append(f"Antenna {int(ant)}")
    if "GATE_LEC" in failed_ids:
        parts.append("LEC failed")
    if inputs.missing_macro_gds:
        parts.append(inputs.missing_macro_gds)
    if "GATE_HARDEN_ARTIFACTS" in failed_ids and harden is not None:
        parts.append(f"Harden missing {int(harden)}")
    if setup_ws is not None and setup_ws < 0:
        parts.append(f"Setup {setup_ws:.3f} ns")
    elif "GATE_SETUP_NVP" in failed_ids and setup_nvp is not None:
        parts.append(f"Setup NVP {int(setup_nvp)}")
    if hold_ws is not None and hold_ws < 0:
        parts.append(f"Hold {hold_ws:.3f} ns")
    elif "GATE_HOLD_NVP" in failed_ids and hold_nvp is not None:
        parts.append(f"Hold NVP {int(hold_nvp)}")
    return ", ".join(parts) if parts else "Physical and timing violations"


def evaluate_feasibility(inputs) -> Feasibility:
    gates = [
        _lec_gate(spec, inputs)
        if spec.id == "GATE_LEC"
        else (_slack_gate(spec, inputs) if spec.tns_metric else _count_gate(spec, inputs))
        for spec in WORKSPACE_GATES
        if _should_include_gate(spec, inputs)
    ]

    if inputs.missing_macro_gds:
        gates.append(
            FeasibilityGate(
                id="GATE_GDS_COMPLETENESS",
                stage="HARDEN",
                state="failed",
                predicate="All cell masters have physical layouts",
                blocks_tapeout=True,
                metrics=[],
                reason=inputs.missing_macro_gds,
            )
        )
    blocking_gates = [gate for gate in gates if gate.blocks_tapeout]
    failed_blocking = [gate for gate in blocking_gates if gate.state == "failed"]
    if failed_blocking:
        status = _PHYSICAL_FAIL
    elif any(gate.availability == "corrupt" for gate in blocking_gates):
        status = _UNKNOWN
    elif any(gate.availability == "not_verified" for gate in blocking_gates):
        status = _NOT_VERIFIED
    else:
        status = _PASS

    if status == _PHYSICAL_FAIL:
        failed_sta = [g for g in failed_blocking if g.stage == "STA"]
        failed_phys = [g for g in failed_blocking if g.stage in ("DRC", "LVS", "ANTENNA", "LEC")]
        failed_harden = [g for g in failed_blocking if g.stage == "HARDEN"]
        if failed_sta and not failed_phys and not failed_harden:
            verdict = "TIMING_FAIL"
            failure_domain = "timing_only"
        elif (failed_phys or failed_harden) and failed_sta:
            verdict = _PHYSICAL_FAIL
            failure_domain = "physical_and_timing"
        elif failed_harden and not failed_phys and not failed_sta:
            verdict = _PHYSICAL_FAIL
            failure_domain = "artifacts_only"
        else:
            verdict = _PHYSICAL_FAIL
            failure_domain = "physical_only"
    else:
        verdict = _PASS if status == _PASS else "INCOMPLETE"
        failure_domain = "none"

    closure_gap = _build_closure_gap(failure_domain, blocking_gates, inputs)
    return Feasibility(
        status=status,
        gates=gates,
        verdict=verdict,
        failure_domain=failure_domain,
        closure_gap=closure_gap,
    )
