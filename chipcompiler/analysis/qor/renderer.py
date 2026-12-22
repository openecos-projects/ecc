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
    if analysis.calibration_preset != "default":
        lines.append(f"  Calibration        : {analysis.calibration_preset}")
    if analysis.interim_summary is not None:
        interim = analysis.interim_summary
        lines.append(
            f"  INTERIM PROGRESS   : {_fmt(interim.score)} / 100 ({interim.status}, "
            f"Coverage: {_fmt(_pct(interim.coverage))}%)"
        )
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
    lines.append("=" * WIDTH)
    return "\n".join(lines)


def _feasibility_line(feasibility) -> str:
    blocking = [gate for gate in feasibility.gates if gate.blocks_tapeout]
    if feasibility.status == "PASS":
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
        return f"PHYSICAL_FAIL [Failed gates: {', '.join(failed)}]"
    unverified = [
        f"{gate.id}({gate.availability}{': ' + gate.reason if gate.reason else ''})"
        for gate in blocking
        if gate.state == "unavailable"
    ]
    return f"{feasibility.status} [Gates awaiting evidence: {', '.join(unverified) or 'none'}]"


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
