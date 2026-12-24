"""ASCII CLI renderer for the QoR analysis report (spec §12.1 layout).

The renderer takes the assembled analysis plus the loader inputs (for
the raw engineering numbers in the breakdown notes); passing only the
analysis renders the same layout without detail notes.
"""

WIDTH = 78


def _fmt(value, digits=1):
    return "-" if value is None else f"{value:.{digits}f}"


def _fmt_signed(value, unit="ns"):
    if value is None:
        return "-"
    if value == 0:
        return f"0{unit}"
    return f"{value:+g}{unit}" if unit else f"{value:+g}"


def _pct(value):
    return None if value is None else value * 100.0


def render_markdown(analysis, text: str, delta=None) -> str:
    """Lead Markdown exports with signoff verdicts, preserving the full text report."""
    lines = ["# ECC QoR", "", "| Workspace | Verdict | Closure gap |", "|---|---|---|"]
    if delta:
        lines.append(f"| Baseline | {delta.verdict_before} | {delta.closure_gap_before or '-'} |")
    feasibility = analysis.feasibility
    lines.append(f"| Current | {feasibility.verdict} | {feasibility.closure_gap or '-'} |")
    return "\n".join([*lines, "", "```text", text.rstrip(), "```", ""])


def render(analysis, inputs=None) -> str:
    feasibility = analysis.feasibility
    evidence = analysis.evidence
    summary = analysis.scalar_summary
    record = analysis.qor_record

    lines: list = []
    lines.append("=" * WIDTH)
    lines.append(f"  ECC QoR ANALYSIS REPORT - Design: {analysis.design or '<design>'}")
    lines.append(f"  Workspace: {analysis.workspace}")
    lines.append("=" * WIDTH)

    lines.append(f"  FEASIBILITY STATUS : {_feasibility_line(feasibility)}")
    closure_gap = getattr(feasibility, "closure_gap", None)
    if closure_gap:
        lines.append(f"  CLOSURE GAP        : {closure_gap}")

    evidence_detail = (
        f"Integrity: {_fmt(_pct(evidence.integrity))}%, "
        f"Coverage: {_fmt(_pct(evidence.coverage))}%, "
        f"Consistency: {_fmt(_pct(evidence.consistency))}%"
    )
    lines.append(f"  EVIDENCE STATE     : {evidence.state} [{evidence_detail}]")

    provisional = " (provisional)" if summary.band_provisional else ""
    coverage = (
        f", Coverage: {_fmt(_pct(summary.coverage))}%" if summary.coverage is not None else ""
    )
    lines.append(
        f"  QoR COMPOSITE      : {_fmt(summary.score)} / 100 "
        f"(Status: {summary.status}{provisional}, Profile: {summary.profile}{coverage})"
    )
    potential = getattr(analysis, "quality_potential_summary", None)
    if potential is not None:
        pot_cov = (
            f", Coverage: {_fmt(_pct(potential.coverage))}%"
            if potential.coverage is not None
            else ""
        )
        lines.append(
            f"  QUALITY POTENTIAL  : {_fmt(potential.score)} / 100 "
            f"({potential.status}, Profile: {potential.profile}{pot_cov})"
        )
    if analysis.calibration_preset != "default":
        lines.append(f"  Calibration        : {analysis.calibration_preset}")
    if analysis.interim_summary is not None:
        interim = analysis.interim_summary
        lines.append(
            f"  INTERIM PROGRESS   : {_fmt(interim.score)} / 100 ({interim.status}, "
            f"Coverage: {_fmt(_pct(interim.coverage))}%)"
        )
    priors_src = getattr(analysis, "priors_source", None)
    if isinstance(priors_src, dict) and priors_src.get("active"):
        rel = priors_src.get("release_id") or "external"
        lines.append(f"  Calibration Priors : {rel} ({priors_src.get('match_level', 'active')})")
    for warning in analysis.config_warnings:
        lines.append(f"  CONFIG WARNING     : {warning}")
    lines.append("-" * WIDTH)

    lines.append("  [PHYSICAL QoR RECORD BREAKDOWN]")
    for label, key, note in (
        ("Timing Quality (Q_T)      ", "timing", _timing_note(analysis)),
        ("Interconnect Quality (Q_I)", "interconnect", _interconnect_note(analysis)),
        ("Area Efficiency (Q_A)     ", "area", _area_note(analysis, inputs)),
        ("Power Quality (Q_P)       ", "power", _power_note(analysis, inputs)),
        ("Robustness (Q_R)          ", "robustness", _robustness_note(analysis, inputs)),
    ):
        dimension = record[key]
        lines.append(
            f"    {label}: {_fmt(dimension.value)} / 100 [{dimension.state}] {note}".rstrip()
        )
    lines.append("-" * WIDTH)

    early_warning = getattr(analysis, "pre_route_early_warning", None)
    if early_warning is not None and getattr(early_warning, "triggered", False):
        lines.append("  [PRE-ROUTE EARLY WARNING]")
        lines.append(f"    Severity : {early_warning.severity}")
        for reason in early_warning.reasons:
            lines.append(f"    Reason   : {reason}")
        if early_warning.recommended_action:
            lines.append(f"    Action   : {early_warning.recommended_action}")
        lines.append("-" * WIDTH)

    anatomy = getattr(analysis, "critical_path_anatomy", None)
    if anatomy is not None:
        lines.append("  [CRITICAL PATH ANATOMY]")
        io_tag = " [IO]" if anatomy.is_io_path else ""
        lines.append(
            f"    Worst {anatomy.analysis_type.title()} : {_fmt_signed(anatomy.slack_ns)} "
            f"({anatomy.worst_corner or '-'}, "
            f"Class: {anatomy.bottleneck_class}){io_tag}"
        )
        lines.append(f"    Endpoints   : {anatomy.start_point} -> {anatomy.end_point}")
        lines.append(
            f"    Structure   : {anatomy.logic_levels} logic levels "
            f"({anatomy.buffer_count} buf/inv), "
            f"Cell {anatomy.cell_delay_ns:.3f}ns ({anatomy.cell_delay_pct:.2f}%) / "
            f"Net {anatomy.net_delay_ns:.3f}ns ({anatomy.net_delay_pct:.2f}%)"
        )
        lines.append("-" * WIDTH)

    trajectory = getattr(analysis, "stage_trajectory", None)
    if trajectory is not None and len(getattr(trajectory, "points", ())) >= 2:
        lines.append("  [STAGE TRAJECTORY]")
        stage_bits = []
        for pt in trajectory.points:
            detail = []
            if pt.cell_growth_vs_synth is not None:
                detail.append(f"{pt.cell_growth_vs_synth:.2f}x")
            if pt.std_ut is not None:
                detail.append(f"ut={pt.std_ut:.2f}")
            if pt.setup_wns_ns is not None:
                detail.append(f"wns={pt.setup_wns_ns:+.3f}ns")
            if detail:
                stage_bits.append(f"{pt.step}({', '.join(detail)})")
        if stage_bits:
            lines.append("    " + " -> ".join(stage_bits))
        summary_bits = []
        if trajectory.final_cell_growth is not None:
            summary_bits.append(f"Final logic growth: {trajectory.final_cell_growth:.2f}x")
        if trajectory.sharpest_growth_step and trajectory.sharpest_growth_delta is not None:
            summary_bits.append(
                f"Sharpest jump: {trajectory.sharpest_growth_step} "
                f"(+{trajectory.sharpest_growth_delta:.2f}x)"
            )
        if summary_bits:
            lines.append("    " + " | ".join(summary_bits))
        lines.append("-" * WIDTH)

    blockers = [d for d in analysis.diagnoses if d.state == "FAIL"]
    watches = [d for d in analysis.diagnoses if d.state != "FAIL"]

    lines.append("  [PRIMARY DIAGNOSES]")
    if not any(gate.blocks_tapeout and gate.state == "failed" for gate in feasibility.gates):
        lines.append("    (No active feasibility blockers detected)")
    for diagnosis in blockers:
        lines.append(
            f"  [FAIL] {diagnosis.diagnosis_id} "
            f"(Severity: {diagnosis.severity:.2f}, Confidence: {diagnosis.diagnosis_confidence})"
        )
        lines.append(f"       {diagnosis.interpretation}")
        for metric in diagnosis.supporting_metrics:
            lines.append(f"       --> {metric.name}: {metric.value:g} {metric.unit}".rstrip())
    lines.append("")
    lines.append("  [WATCH & OPPORTUNITY DIAGNOSES]")
    if not watches:
        lines.append("    (None)")
    for diagnosis in watches:
        label = "OPPORTUNITY" if diagnosis.state == "OPPORTUNITY" else "WATCH"
        lines.append(
            f"  [{label}] {diagnosis.diagnosis_id} "
            f"(Severity: {diagnosis.severity:.2f}, Confidence: {diagnosis.diagnosis_confidence})"
        )
        lines.append(f"       {diagnosis.interpretation}")
    lines.append("-" * WIDTH)

    from chipcompiler.analysis.qor.interventions import prioritize

    lines.append("  [PRIORITIZED INTERVENTION HYPOTHESES]")
    ranked = prioritize(analysis.diagnoses)
    if not ranked:
        lines.append("    (None)")
    for index, intervention in enumerate(ranked, start=1):
        tier_label = intervention.tier.replace("TIER_", "Tier ")
        tier_label = tier_label.replace("_FEASIBILITY", " (Feasibility)")
        tier_label = tier_label.replace("_BOTTLENECK", " (Quality Limiter)")
        tier_label = tier_label.replace("_OPPORTUNITY", " (Opportunity)")
        lines.append(f"    {index}. [{tier_label}] {intervention.hypothesis}")

    prescriptions = getattr(analysis, "prescriptions", None) or []
    if prescriptions:
        lines.append("-" * WIDTH)
        lines.append("  [ACTIONABLE PRESCRIPTIONS]")
        for rx in prescriptions[:5]:
            rerun = f"rerun_from={rx.rerun_from_step}" if rx.rerun_from_step else "review"
            lines.append(
                f"    #{rx.priority_rank} [P{rx.priority_tier}] {rx.title} "
                f"({rx.root_cause_code}, {rerun}, Confidence: {rx.confidence})"
            )
            lines.append(f"       {rx.summary}")
            if rx.param_patch:
                lines.append(f"       Command : {rx.cli_command}")
            lines.append(f"       Impact  : {rx.expected_impact}")
            for guardrail in rx.guardrails[:2]:
                lines.append(f"       Guard   : {guardrail}")
            if rx.escalation:
                lines.append(f"       Escalate: {rx.escalation}")
    lines.append("=" * WIDTH)
    return "\n".join(lines)


def _feasibility_line(feasibility) -> str:
    blocking = [gate for gate in feasibility.gates if gate.blocks_tapeout]
    verdict = feasibility.verdict or feasibility.status
    if verdict == "PASS":
        advisory_failed = [
            gate.id
            for gate in feasibility.gates
            if not gate.blocks_tapeout and gate.state == "failed"
        ]
        if advisory_failed:
            return (
                f"PASS [All {len(blocking)} Blocking Signoff Gates Clean; "
                f"Advisory warnings: {', '.join(advisory_failed)}]"
            )
        if any(not gate.blocks_tapeout and gate.state != "passed" for gate in feasibility.gates):
            return f"PASS [All {len(blocking)} Blocking Signoff Gates Clean]"
        return f"PASS [All {len(feasibility.gates)} Physical Signoff Gates Clean]"
    failed = [gate.id for gate in blocking if gate.state == "failed"]
    if failed:
        domain = feasibility.failure_domain
        detail = f" ({domain})" if domain != "none" else ""
        return f"{verdict}{detail} [Failed gates: {', '.join(failed)}]"
    unverified = [
        f"{gate.id}({gate.availability}{': ' + gate.reason if gate.reason else ''})"
        for gate in blocking
        if gate.state == "unavailable"
    ]
    return f"{verdict} [Gates awaiting evidence: {', '.join(unverified) or 'none'}]"


def _timing_note(analysis):
    slack = None
    for gate in analysis.feasibility.gates:
        if gate.id == "GATE_SETUP_SLACK" and gate.timing_slack is not None:
            slack = gate.timing_slack
    if slack is None:
        return "(WS: -)"
    return f"(WS: {_fmt_signed(slack.ws_ns)}, WNS: {_fmt_signed(slack.wns_ns)})"


def _interconnect_note(analysis):
    inflation = analysis.inflation
    if inflation.i_total is not None:
        i_text = f"I_total: {_fmt(inflation.i_total, 3)}"
    elif (signal := _feature_value(analysis, "interconnect", "F_RT_I_SIGNAL")) is not None:
        i_text = f"I_signal: {_fmt(signal, 3)}"
    elif inflation.i_place is not None:
        # Without a net mapping the score rests on the placement side alone.
        route = (
            "placement side only: route nets are not matched to placement nets"
            if inflation.compatibility_status == "INCOMPATIBLE"
            else f"{inflation.compatibility_status} route side"
        )
        i_text = f"I_place: {_fmt(inflation.i_place, 3)} ({route})"
    else:
        return "(I: -)"
    congestion = (
        f"S_cong: {_fmt(inflation.congestion_severity, 2)}"
        if inflation.congestion_severity is not None
        else "S_cong: -"
    )
    return f"({i_text}, {congestion})"


def _feature_value(analysis, dimension, key):
    return next(
        (f.value for f in analysis.qor_record[dimension].features if f.feature_id == key), None
    )


def _area_note(analysis, inputs):
    util = _feature_value(analysis, "area", "F_AREA_STD_UTIL")
    if util is not None:
        tag = (
            ", pad-limited"
            if inputs and inputs.layout_route and inputs.layout_route.pad_limited
            else ""
        )
        return f"(Std-cell utilization: {util:.1%}{tag})"
    if inputs is None:
        return ""
    utilization = inputs.value("core_utilization")
    if utilization is None:
        return ""
    return f"(Core Util: {utilization * 100:.1f}%)"


def _fmt_power(value_uw):
    """Format a power in microwatts with an auto-scaled unit (uW, mW or W)."""
    magnitude = abs(value_uw)
    if magnitude >= 1e6:
        return f"{value_uw / 1e6:.3f}W"
    if magnitude >= 1e3:
        return f"{value_uw / 1e3:.3f}mW"
    return f"{value_uw:.2f}uW"


def _power_note(analysis, inputs):
    observation = getattr(analysis, "power", None)
    total = getattr(observation, "total_uw", None)
    budget = getattr(observation, "budget_uw", None)
    if total is None and inputs is not None:
        total = inputs.power_total_uw
    if budget is None and inputs is not None:
        budget = inputs.power_budget_uw
    if total is not None:
        if budget is not None:
            return f"(Ptotal: {_fmt_power(total)} of {_fmt_power(budget)})"
        norm = getattr(observation, "normalized_uw_per_mhz_kgate", None)
        band = getattr(observation, "advisory_band", "UNKNOWN")
        if norm is not None:
            return (
                f"(Ptotal: {_fmt_power(total)}; no budget declared; "
                f"{norm:.2f} uW/MHz/kCell [{band}])"
            )
        return f"(Ptotal: {_fmt_power(total)}; no budget declared)"
    if budget is None:
        if observation is None and inputs is None:
            return "(UNKNOWN)"
        return "(No budget declared)"
    return "(UNKNOWN)"


def _robustness_note(analysis, inputs):
    parts = []
    for feature, label in (
        ("F_CTS_SKEW_RATIO", "Clock skew / period"),
        ("F_EMIR_IR_DROP_PCT", "Worst voltage deviation"),
        ("F_EMIR_VDD_WORST_DROP_PCT", "VDD IR drop"),
        ("F_EMIR_VSS_WORST_BOUNCE_PCT", "VSS ground bounce"),
    ):
        value = _feature_value(analysis, "robustness", feature)
        if value is not None:
            if (
                feature == "F_EMIR_IR_DROP_PCT"
                and inputs
                and inputs.emir
                and inputs.emir.advisory_only
            ):
                label += " (advisory only)"
            parts.append(f"{label}: {value:.2%}")
    imbalance = None
    for feature in analysis.qor_record["robustness"].features:
        if feature.feature_id == "F_CTS_BUF_IMBAL":
            imbalance = feature.value
    if imbalance is not None:
        parts.append(f"CTS Imbal: {_fmt(imbalance, 1)}")
    if inputs and inputs.corners:
        spread = max(c.setup_ws for c in inputs.corners) - min(c.setup_ws for c in inputs.corners)
        parts.append(f"PVT Spread: {spread:.2f}ns")
    return f"({', '.join(parts)})" if parts else ""
