"""Supplement published metrics with native step reports from the same attempt."""

from pathlib import Path
from typing import Any, Protocol


class ReportContext(Protocol):
    step_dir: Path | None
    feature_data: dict[str, Any]
    qor_metrics: dict[str, dict[str, Any]]

    def current_report(self, name: str, started_at: float) -> Path | None: ...


def clock_sinks(feature: dict) -> int | None:
    timing = feature.get("timing_quality")
    if not isinstance(timing, dict):
        return None
    clocks = timing.get("clocks")
    if (
        not isinstance(clocks, list)
        or len(clocks) != timing.get("clock_count")
        or (not clocks and timing.get("availability") != "no_clocks")
    ):
        return None
    total = 0
    for row in clocks:
        count = row.get("sink_count") if isinstance(row, dict) else None
        if type(count) is not int or count < 0:
            return None
        total += count
    return total


def sta_scenarios(context: ReportContext, started_at: float) -> None:
    from chipcompiler.analysis.diagnostics.sta import read_sta_qor_summary

    directory = context.step_dir
    if directory is None:
        return
    root = directory / "feature"
    for candidate in sorted(root.glob("*/*/qor_summary.json")):
        path = context.current_report(candidate.relative_to(directory).as_posix(), started_at)
        if path is None:
            continue
        scenario = candidate.parent.relative_to(root).as_posix()
        summary = read_sta_qor_summary(scenario, path, require_hold=False)
        if summary:
            for mode, slack in (("setup", summary.setup_wns), ("hold", summary.hold_wns)):
                if slack is not None and slack < 0:
                    context.qor_metrics.setdefault(
                        f"sta_{mode}_wns", {"value": slack, "corner": scenario}
                    )


def drc_marker(context: ReportContext, started_at: float) -> None:
    sample = context.feature_data.get("sample_violation")
    if isinstance(sample, dict) and {"rule", "layer", "x", "y"} <= sample.keys():
        context.feature_data["violations"] = [sample]
        return
    path = context.current_report("feature/drc_violations.json.gz", started_at) or (
        context.current_report("data/drc/violation_map.json", started_at)
    )
    if path:
        from chipcompiler.utility import JsonReadError, json_read_strict

        try:
            rows: object = json_read_strict(path)
        except (OSError, JsonReadError):
            return
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            row = rows[0]
            shape = row.get("shape")
            if isinstance(shape, list) and len(shape) >= 5 and isinstance(row.get("type"), str):
                context.feature_data.setdefault("number", len(rows))
                context.feature_data["violations"] = [
                    {"rule": row["type"], "layer": shape[4], "x": shape[0], "y": shape[1]}
                ]
