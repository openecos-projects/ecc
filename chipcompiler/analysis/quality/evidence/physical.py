"""Evidence at different checkpoints. Router observations never replace final checks."""

from chipcompiler.analysis.qor.physical import select_dr
from chipcompiler.analysis.quality.evidence.stages import feature, supported
from chipcompiler.analysis.quality.evidence.values import MAX_ROWS, amount, flag
from chipcompiler.analysis.quality.evidence.violations import violations
from chipcompiler.analysis.quality.reader import (
    Workspace,
    identifier,
    label,
    mapping,
    quantity,
    records,
)
from chipcompiler.data.types import SkippableStepEnum, StepEnum


def _routing(ws: Workspace, *, summary_only: bool) -> dict:
    name = StepEnum.ROUTING
    route = supported(ws, name, feature(ws, name).get("routing"))
    selected = select_dr(route)
    committed = None
    if selected and selected.selection == "committed":
        committed = quantity(selected.row.get("iter"))
    measured = mapping(route.get("stage_measured"))
    rows = route.get("DR")
    if not isinstance(rows, list) or ("stage_measured" in route and measured.get("DR") is not True):
        rows = []
    if rows and selected is None:
        ws.issue("route_selection_unknown", "feature", name)

    if summary_only:
        return {"committedIteration": committed, "iterations": [], "truncated": bool(rows)}
    indices = set(range(min(len(rows), MAX_ROWS)))
    if len(rows) > MAX_ROWS:
        # Retain the last observation and the adopted result, which may differ.
        indices = set(range(MAX_ROWS - 2)) | {len(rows) - 1}
        if selected:
            indices.add(selected.index)
    iterations = []
    for i in sorted(indices):
        row = mapping(rows[i])
        number = quantity(row.get("iter"))
        if number is None:
            continue
        iterations.append(
            {
                "iteration": number,
                "violations": quantity(row.get("total_violation_num")),
                "wireUm": (
                    amount(row.get("total_wire_length"))
                    if route.get("wirelength_unit", "um") == "um"
                    else None
                ),
                "vias": quantity(row.get("total_via_num")),
            }
        )
    return {
        "committedIteration": committed,
        "iterations": iterations,
        "truncated": len(iterations) != len(rows),
    }


def _clocks(ws: Workspace) -> list[dict]:
    cts = mapping(feature(ws, StepEnum.CTS).get("cts"))
    quality = supported(ws, StepEnum.CTS, cts.get("timing_quality"))
    if quality.get("availability", "available") != "available":
        return []
    rows = records(quality.get("clocks"))
    clocks = [
        {
            "name": name,
            "sinks": quantity(row.get("sink_count")),
            "initialSkewNs": amount(row.get("initial_skew_ns")),
            "optimizedSkewNs": amount(row.get("optimized_skew_ns")),
            "targetSkewNs": amount(row.get("target_skew_ns")),
            "targetMet": flag(row.get("target_met")),
        }
        for row in rows[:MAX_ROWS]
        if (name := label(row.get("clock")))
    ]
    if len(clocks) != quality.get("clock_count", len(rows)):
        ws.issue("clock_coverage_partial", "feature", StepEnum.CTS)
    return clocks


def _antenna(ws: Workspace) -> dict:
    step = StepEnum.ANTENNA_CHECK
    data = supported(ws, step, feature(ws, step).get("antenna_check"))
    pins = quantity(data.get("pins_with_gate_area"))
    nets = quantity(data.get("signal_net_count"))
    total = quantity(data.get("violation_count"))
    if total == 0 and (not pins or not nets):
        ws.issue("antenna_coverage_unknown", "feature", step)
    return {
        "total": total,
        "gatePins": pins,
        "signalNets": nets,
        "missingPins": quantity(data.get("pins_missing_antenna_info")),
        "skippedSegments": quantity(data.get("skipped_segments")),
    }


def physical(ws: Workspace, *, summary_only: bool) -> dict:
    drc = feature(ws, StepEnum.DRC)
    lvs = feature(ws, StepEnum.LVS)
    rows = records(supported(ws, StepEnum.LVS, lvs.get("lvs", lvs)).get("connectivity"))
    connectivity = [
        {
            "scope": scope,
            "open": quantity(mapping(row.get("open")).get("count")),
            "short": quantity(mapping(row.get("short")).get("count")),
            "total": quantity(row.get("total")),
        }
        for row in rows[:MAX_ROWS]
        if (scope := label(row.get("connectivity")))
    ]
    if len(connectivity) < len(rows):
        ws.issue("connectivity_partial", "feature", StepEnum.LVS)
    lec_step = SkippableStepEnum.POST_ROUTE_LEC
    lec = supported(ws, lec_step, feature(ws, lec_step).get("lec"))
    status, proven = lec.get("status"), flag(lec.get("proven"))
    if identifier(status) and proven is not None and (status == "proven") != proven:
        ws.issue("lec_status_conflict", "feature", lec_step)
        status, proven = "conflict", None
    return {
        **violations(ws, drc, lvs, summary_only=summary_only),
        "connectivity": connectivity,
        "antenna": _antenna(ws),
        "lec": {
            "status": status if identifier(status) else None,
            "proven": proven,
        },
        "routing": _routing(ws, summary_only=summary_only),
        "clocks": _clocks(ws),
    }
