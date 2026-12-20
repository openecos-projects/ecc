"""Translate iSTA setup paths and corner totals into the timing measurement."""

import re
from pathlib import Path

from chipcompiler.analysis.qor.sta import read_sta_qor_summary, read_sta_timing_paths
from chipcompiler.data.artifacts.names import POST_SYNTHESIS_STA_CORNER as CORNER
from chipcompiler.data.artifacts.names import STA_QOR_SUMMARY_FILENAME, STA_TIMING_PATHS_FILENAME
from chipcompiler.tools.yosys.area.measure import HIGH_FANOUT
from chipcompiler.utility import json_read

GROUPS = ("reg2reg", "in2reg", "reg2out", "in2out")


def _group(path: dict) -> str:
    # Native path_group names the capture clock. Ports have no owning instance.
    stages = path["stages"]
    launch = stages[0]["instance"] if stages else ":" in path["start_point"]
    capture = stages[-1]["instance"] if stages else ":" in path["end_point"]
    return ("reg" if launch else "in") + "2" + ("reg" if capture else "out")


def _text_paths(directory: Path) -> list[dict]:
    """Read per-group samples and fanout omitted from the global JSON ranking."""
    paths = []
    for group in GROUPS:
        report = directory / f"timing_max_{group}.rpt"
        if not report.is_file():
            continue
        for block in report.read_text().split("Startpoint:")[1:]:
            endpoint = re.search(r"Endpoint:\s+(\S+)", block)
            arrival = re.search(r"data arrival time\s+([-\d.]+)", block)
            required = re.search(r"data required time\s+([-\d.]+)", block)
            slack = re.search(r"slack \(\w+\)\s+([-\d.]+)", block)
            if not (endpoint and arrival and required and slack):
                continue
            # Only driver rows have fanout. Stop before the capture clock section.
            drivers = re.findall(
                r"(?m)^\s*(\S+)/\S+\s+\((\S+)\)\s+(\d+)\s+([-\d.]+)\s+[-\d.]+",
                block[: arrival.start()],
            )
            paths.append(
                {
                    "group": group,
                    "start_point": block.split()[0],
                    "end_point": endpoint[1],
                    "arrival_ns": float(arrival[1]),
                    "required_ns": float(required[1]),
                    "slack_ns": float(slack[1]),
                    "stages": [
                        {
                            "kind": "cell_arc",
                            "instance": inst,
                            "cell": cell,
                            "incremental_delay_ns": float(delay),
                            "fanout": int(fanout),
                        }
                        for inst, cell, fanout, delay in drivers
                    ],
                }
            )
    return paths


def _critical(path: dict, rank: int, macros: set[str], high_fanout: set[str]) -> dict:
    arcs = [stage for stage in path["stages"] if stage["kind"] == "cell_arc"]
    cells = [
        {"instance": arc["instance"], "master": arc["cell"], "delayNs": arc["incremental_delay_ns"]}
        for arc in arcs
        if arc.get("incremental_delay_ns") is not None
    ]
    group = path["group"]
    levels = max(0, len(arcs) - int(group.startswith("reg")))
    if any(arc["cell"] in macros for arc in arcs):
        hint = "macro_arc"
    elif any(arc["instance"] in high_fanout for arc in arcs):
        hint = "high_fanout"
    elif levels > 20:
        hint = "logic_depth"
    elif group != "reg2reg":
        hint = "io_budget"
    else:
        hint = "clean"
    return {
        "rank": rank,
        "pathGroup": group,
        "startpoint": path["start_point"],
        "endpoint": path["end_point"],
        "slackNs": path["slack_ns"],
        "arrivalNs": path["arrival_ns"],
        "requiredNs": path["required_ns"],
        "logicLevels": levels,
        "cellDelayNs": sum((c["delayNs"] for c in cells), 0.0),
        "netDelayNs": 0.0,
        "bottleneckHint": hint,
        "topCells": sorted(cells, key=lambda c: c["delayNs"], reverse=True)[:3],
    }


def _groups(paths: list[dict], samples: list[dict]) -> list[dict]:
    groups = []
    for group in GROUPS:
        members = [p for p in samples if p["group"] == group] or [
            p for p in paths if p["group"] == group
        ]
        if not members:
            continue
        worst = min(members, key=lambda p: p["slack_ns"])
        groups.append(
            {
                "group": group,
                "worstSlackNs": worst["slack_ns"],
                "worstArrivalNs": worst["arrival_ns"],
                "worstRequiredNs": worst["required_ns"],
                "violatingCount": sum(p["slack_ns"] < 0 for p in members),
                "pathCount": len(members),
            }
        )
    return groups


def read_results(
    feature: Path, report: Path, sdc: dict, top_paths: int, macros: set[str]
) -> tuple[str, dict | None, list[dict]]:
    summary_file = feature / CORNER / STA_QOR_SUMMARY_FILENAME
    summary = read_sta_qor_summary(CORNER, summary_file, require_hold=False)
    timing = read_sta_timing_paths(CORNER, feature / CORNER / STA_TIMING_PATHS_FILENAME)
    paths = (
        [{**p, "group": _group(p)} for p in timing.paths if p["analysis_type"] == "setup"]
        if timing
        else []
    )
    samples = _text_paths(report / CORNER)
    if not paths:
        paths = samples
    if summary is None:
        data = json_read(summary_file)
        if (
            not paths
            and data.get("path_groups") == []
            and data.get("summary")
            == {
                "setup": None,
                "hold": None,
            }
        ):
            return "no_constrained_paths", None, []
        return "sta_failed", None, []
    if not paths:
        return ("no_constrained_paths" if timing else "sta_failed"), None, []
    paths.sort(key=lambda p: p["slack_ns"])
    period = sdc["clockPeriodNs"]
    delay = period - summary.setup_wns
    sta = {
        "corner": CORNER,
        "wireloadModel": "zero_wireload",
        "targetFrequencyMhz": sdc["targetFrequencyMhz"],
        "clockPeriodNs": period,
        "setupWnsNs": summary.setup_wns,
        "setupTnsNs": summary.setup_tns,
        "setupNvp": summary.setup_nvp,
        "postSynthFmaxMhz": round(1000.0 / delay, 2) if period > 0 and delay > 0 else None,
        "verifiedSignoffFmaxMhz": None,
        "holdWnsNs": summary.hold_wns,
        "holdTnsNs": summary.hold_tns,
        "holdNvp": summary.hold_nvp,
        "drvViolations": {
            "maxTransition": summary.max_transition_violations,
            "maxCapacitance": summary.max_capacitance_violations,
            "maxFanout": summary.max_fanout_violations,
        },
        "pathGroups": _groups(paths, samples),
    }
    high_fanout = {
        arc["instance"]
        for sample in samples
        for arc in sample["stages"]
        if arc["fanout"] >= HIGH_FANOUT
    }
    critical = [_critical(p, i, macros, high_fanout) for i, p in enumerate(paths[:top_paths], 1)]
    return "complete", sta, critical
