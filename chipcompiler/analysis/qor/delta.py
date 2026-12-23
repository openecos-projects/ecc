"""Cross-workspace QoR delta comparison and ASCII renderer (V5)."""

from __future__ import annotations

import dataclasses
from typing import Any

from chipcompiler.analysis.qor.models import QorAnalysis, to_dict

WIDTH = 78

_FEASIBILITY_RANK = {
    "PHYSICAL_FAIL": 0,
    "TIMING_FAIL": 1,
    "UNKNOWN": 2,
    "NOT_VERIFIED": 2,
    "PASS": 3,
}


@dataclasses.dataclass(frozen=True)
class QorDelta:
    """Structured delta between a current workspace QoR analysis and a baseline."""

    current_workspace: str
    baseline_workspace: str
    current_design: str
    baseline_design: str
    verdict: str  # improved | mixed | regressed | unchanged
    feasibility_before: str
    feasibility_after: str
    verdict_before: str
    verdict_after: str
    score_before: float | None
    score_after: float | None
    score_delta: float | None
    potential_score_before: float | None
    potential_score_after: float | None
    potential_score_delta: float | None
    dimensions: dict[str, dict[str, float | None]]
    metrics: dict[str, dict[str, float | None]]
    improvements: list[str]
    regressions: list[str]

    def to_dict(self) -> dict[str, Any]:
        result = to_dict(self)
        if not isinstance(result, dict):
            raise TypeError("QorDelta did not serialize to an object")
        return result


def _diff(after: float | None, before: float | None) -> float | None:
    if after is None or before is None:
        return None
    return after - before


def _pct_diff(after: float | None, before: float | None) -> float | None:
    if after is None or before is None or before <= 0:
        return None
    return ((after - before) / before) * 100.0


def _effective_potential(analysis: QorAnalysis) -> float | None:
    if analysis.feasibility.status == "PASS" and analysis.scalar_summary.score is not None:
        return analysis.scalar_summary.score
    potential = getattr(analysis, "quality_potential_summary", None)
    if potential is not None and potential.score is not None:
        return potential.score
    interim = getattr(analysis, "interim_summary", None)
    if interim is not None and interim.score is not None:
        return interim.score
    return analysis.scalar_summary.score


def _gate_slack(analysis: QorAnalysis, gate_id: str) -> float | None:
    for gate in getattr(analysis.feasibility, "gates", []):
        if gate.id == gate_id and getattr(gate, "timing_slack", None) is not None:
            return gate.timing_slack.ws_ns
    return None


def _feature_val(analysis: QorAnalysis, dim_key: str, feature_id: str) -> float | None:
    dim = analysis.qor_record.get(dim_key) if isinstance(analysis.qor_record, dict) else None
    if dim is None:
        return None
    for feat in getattr(dim, "features", []):
        if feat.feature_id == feature_id:
            return feat.value
    return None


def _extract_metrics(analysis: QorAnalysis, inputs=None) -> dict[str, float | None]:
    setup_wns = (
        inputs.value("sta_setup_wns")
        if inputs is not None and inputs.value("sta_setup_wns") is not None
        else _gate_slack(analysis, "GATE_SETUP_SLACK")
    )
    hold_wns = (
        inputs.value("sta_hold_wns")
        if inputs is not None and inputs.value("sta_hold_wns") is not None
        else _gate_slack(analysis, "GATE_HOLD_SLACK")
    )
    tclk = analysis.tclk_ns
    fmax_mhz: float | None = None
    if tclk is not None and setup_wns is not None and (tclk - setup_wns) > 0:
        fmax_mhz = 1000.0 / (tclk - setup_wns)

    drc = inputs.value("drc_count") if inputs is not None else None
    if drc is None:
        for gate in getattr(analysis.feasibility, "gates", []):
            if gate.id == "GATE_DRC" and gate.state == "passed":
                drc = 0.0

    lvs = inputs.value("lvs_count") if inputs is not None else None
    if lvs is None:
        for gate in getattr(analysis.feasibility, "gates", []):
            if gate.id == "GATE_LVS" and gate.state == "passed":
                lvs = 0.0

    tdrc: float | None = None
    if inputs is not None:
        vals = [
            v
            for k in (
                "sta_max_transition_violation_count",
                "sta_max_capacitance_violation_count",
                "sta_max_fanout_violation_count",
            )
            if (v := inputs.value(k)) is not None
        ]
        if vals:
            tdrc = float(sum(vals))

    die_area: float | None = None
    if inputs is not None:
        die_area = inputs.value("die_area")
        if die_area is None and inputs.layout_route is not None:
            die_area = inputs.layout_route.die_area

    power_uw = analysis.power.total_uw if getattr(analysis, "power", None) is not None else None
    if power_uw is None and inputs is not None:
        power_uw = inputs.power_total_uw

    std_ut: float | None = None
    if inputs is not None:
        std_ut = inputs.value("effective_std_cell_utilization")
        if std_ut is None:
            traj = getattr(inputs, "stage_trajectory", None)
            if traj is not None:
                for pt in reversed(traj.points):
                    if pt.std_ut is not None:
                        std_ut = pt.std_ut
                        break
    if std_ut is None:
        std_ut = _feature_val(analysis, "area", "F_AREA_STD_UTIL")
    if std_ut is None and inputs is not None:
        std_ut = inputs.value("core_utilization")

    return {
        "setup_wns_ns": setup_wns,
        "hold_wns_ns": hold_wns,
        "fmax_mhz": fmax_mhz,
        "drc_count": drc,
        "lvs_count": lvs,
        "tdrc_count": tdrc,
        "die_area_um2": die_area,
        "power_uw": power_uw,
        "std_ut": std_ut,
    }


def compare_qor_analyses(
    current: QorAnalysis,
    baseline: QorAnalysis,
    current_inputs=None,
    baseline_inputs=None,
) -> QorDelta:
    """Compare ``current`` against ``baseline`` across feasibility, scores, and raw metrics."""
    feas_before = baseline.feasibility.status
    feas_after = current.feasibility.status
    verdict_before = getattr(baseline.feasibility, "verdict", "") or feas_before
    verdict_after = getattr(current.feasibility, "verdict", "") or feas_after

    score_before = baseline.scalar_summary.score
    score_after = current.scalar_summary.score
    score_delta = _diff(score_after, score_before)

    pot_before = _effective_potential(baseline)
    pot_after = _effective_potential(current)
    pot_delta = _diff(pot_after, pot_before)

    dimensions: dict[str, dict[str, float | None]] = {}
    for key in ("timing", "interconnect", "area", "power", "robustness"):
        b_dim = baseline.qor_record.get(key)
        c_dim = current.qor_record.get(key)
        b_val = b_dim.value if b_dim is not None else None
        c_val = c_dim.value if c_dim is not None else None
        dimensions[key] = {
            "before": b_val,
            "after": c_val,
            "delta": _diff(c_val, b_val),
        }

    b_metrics = _extract_metrics(baseline, baseline_inputs)
    c_metrics = _extract_metrics(current, current_inputs)
    metrics: dict[str, dict[str, float | None]] = {}
    for key in b_metrics:
        b_val, c_val = b_metrics[key], c_metrics[key]
        entry: dict[str, float | None] = {
            "before": b_val,
            "after": c_val,
            "delta": _diff(c_val, b_val),
        }
        if key in ("die_area_um2", "power_uw"):
            entry["delta_pct"] = _pct_diff(c_val, b_val)
        metrics[key] = entry

    improvements: list[str] = []
    regressions: list[str] = []

    # 1. Feasibility transition
    rank_before = _FEASIBILITY_RANK.get(verdict_before, 2)
    rank_after = _FEASIBILITY_RANK.get(verdict_after, 2)
    if rank_after > rank_before:
        improvements.append(f"Feasibility improved: {verdict_before} -> {verdict_after}")
    elif rank_after < rank_before:
        regressions.append(f"Feasibility regressed: {verdict_before} -> {verdict_after}")

    # 2. DRC / LVS / TDRC
    for key, label in (("drc_count", "DRC"), ("lvs_count", "LVS"), ("tdrc_count", "TDRC")):
        d = metrics[key]["delta"]
        b_val, c_val = metrics[key]["before"], metrics[key]["after"]
        if d is not None and b_val is not None and c_val is not None:
            if d < 0:
                improvements.append(f"{label} reduced: {int(b_val)} -> {int(c_val)} ({int(d):+d})")
            elif d > 0:
                regressions.append(f"{label} increased: {int(b_val)} -> {int(c_val)} ({int(d):+d})")

    # 3. Setup / Hold / Fmax
    setup_d = metrics["setup_wns_ns"]["delta"]
    if setup_d is not None and abs(setup_d) >= 0.005:
        b_val, c_val = metrics["setup_wns_ns"]["before"], metrics["setup_wns_ns"]["after"]
        assert b_val is not None and c_val is not None
        msg = f"Setup WNS: {b_val:+.3f} -> {c_val:+.3f} ns ({setup_d:+.3f} ns)"
        (improvements if setup_d > 0 else regressions).append(msg)

    hold_d = metrics["hold_wns_ns"]["delta"]
    b_hold, c_hold = metrics["hold_wns_ns"]["before"], metrics["hold_wns_ns"]["after"]
    if hold_d is not None and b_hold is not None and c_hold is not None:
        if b_hold < 0 <= c_hold:
            improvements.append(f"Hold closed: {b_hold:+.3f} -> {c_hold:+.3f} ns")
        elif c_hold < 0 <= b_hold:
            regressions.append(f"Hold regressed into violation: {b_hold:+.3f} -> {c_hold:+.3f} ns")
        elif (b_hold < 0 or c_hold < 0) and abs(hold_d) >= 0.005:
            msg = f"Hold WNS: {b_hold:+.3f} -> {c_hold:+.3f} ns ({hold_d:+.3f} ns)"
            (improvements if hold_d > 0 else regressions).append(msg)

    # 4. Area & Power (%)
    area_pct = metrics["die_area_um2"].get("delta_pct")
    if area_pct is not None and abs(area_pct) >= 0.5:
        msg = f"Die area: {area_pct:+.1f}%"
        (improvements if area_pct < 0 else regressions).append(msg)

    power_pct = metrics["power_uw"].get("delta_pct")
    if power_pct is not None and abs(power_pct) >= 0.5:
        msg = f"Total power: {power_pct:+.1f}%"
        (improvements if power_pct < 0 else regressions).append(msg)

    # 5. Potential / Composite score move
    if pot_delta is not None and abs(pot_delta) >= 1.0:
        assert pot_before is not None and pot_after is not None
        msg = f"Quality score: {pot_before:.1f} -> {pot_after:.1f} ({pot_delta:+.1f})"
        (improvements if pot_delta > 0 else regressions).append(msg)

    if improvements and not regressions:
        verdict = "improved"
    elif regressions and not improvements:
        verdict = "regressed"
    elif improvements and regressions:
        verdict = "mixed"
    else:
        verdict = "unchanged"

    return QorDelta(
        current_workspace=current.workspace,
        baseline_workspace=baseline.workspace,
        current_design=current.design,
        baseline_design=baseline.design,
        verdict=verdict,
        feasibility_before=feas_before,
        feasibility_after=feas_after,
        verdict_before=verdict_before,
        verdict_after=verdict_after,
        score_before=score_before,
        score_after=score_after,
        score_delta=score_delta,
        potential_score_before=pot_before,
        potential_score_after=pot_after,
        potential_score_delta=pot_delta,
        dimensions=dimensions,
        metrics=metrics,
        improvements=improvements,
        regressions=regressions,
    )


def _fmt_num(val: float | None, digits: int = 1, *, signed: bool = False) -> str:
    if val is None:
        return "-"
    spec = f"+.{digits}f" if signed else f".{digits}f"
    return format(val, spec)


def render_qor_delta(delta: QorDelta) -> str:
    """Render a cross-workspace QoR delta table in ASCII."""
    lines: list[str] = []
    lines.append("=" * WIDTH)
    lines.append(f"  QoR DELTA COMPARISON - Verdict: {delta.verdict.upper()}")
    lines.append(f"  Baseline : {delta.baseline_workspace}")
    lines.append(f"  Current  : {delta.current_workspace}")
    lines.append("-" * WIDTH)
    lines.append(f"  Feasibility Verdict : {delta.verdict_before} -> {delta.verdict_after}")
    lines.append(
        f"  Composite Score     : {_fmt_num(delta.score_before)} -> {_fmt_num(delta.score_after)} "
        f"({_fmt_num(delta.score_delta, signed=True)})"
    )
    if (
        delta.potential_score_before != delta.score_before
        or delta.potential_score_after != delta.score_after
    ):
        lines.append(
            f"  Quality Potential   : {_fmt_num(delta.potential_score_before)} -> "
            f"{_fmt_num(delta.potential_score_after)} "
            f"({_fmt_num(delta.potential_score_delta, signed=True)})"
        )

    lines.append("-" * WIDTH)
    lines.append("  [DIMENSION DELTAS]")
    for key in ("timing", "interconnect", "area", "power", "robustness"):
        row = delta.dimensions[key]
        lines.append(
            f"    {key:<14}: {_fmt_num(row['before']):>6} -> {_fmt_num(row['after']):>6} "
            f"({_fmt_num(row['delta'], signed=True)})"
        )

    lines.append("-" * WIDTH)
    lines.append("  [KEY METRIC DELTAS]")
    metric_rows = (
        ("Setup WNS (ns)", "setup_wns_ns", 3, False),
        ("Hold WNS (ns)", "hold_wns_ns", 3, False),
        ("Fmax (MHz)", "fmax_mhz", 1, False),
        ("DRC Count", "drc_count", 0, False),
        ("LVS Count", "lvs_count", 0, False),
        ("TDRC Count", "tdrc_count", 0, False),
        ("Die Area (um^2)", "die_area_um2", 1, True),
        ("Power (uW)", "power_uw", 1, True),
        ("Std-Cell Util", "std_ut", 3, False),
    )
    for label, key, digits, show_pct in metric_rows:
        row = delta.metrics[key]
        if row["before"] is None and row["after"] is None:
            continue
        pct_str = ""
        if show_pct and row.get("delta_pct") is not None:
            pct_str = f" [{row['delta_pct']:+.1f}%]"
        lines.append(
            f"    {label:<16}: {_fmt_num(row['before'], digits):>10} -> "
            f"{_fmt_num(row['after'], digits):>10} "
            f"({_fmt_num(row['delta'], digits, signed=True)}){pct_str}"
        )

    if delta.improvements:
        lines.append("-" * WIDTH)
        lines.append("  [IMPROVEMENTS]")
        for item in delta.improvements:
            lines.append(f"    + {item}")
    if delta.regressions:
        lines.append("-" * WIDTH)
        lines.append("  [REGRESSIONS]")
        for item in delta.regressions:
            lines.append(f"    - {item}")
    lines.append("=" * WIDTH)
    return "\n".join(lines)
