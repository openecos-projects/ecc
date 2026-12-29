"""Read-only timing drill-down for one committed ECC STA step."""

import re

from chipcompiler.analysis.qor.metric_registry import METRIC_REGISTRY
from chipcompiler.analysis.quality.files import MIB
from chipcompiler.analysis.quality.reader import Workspace
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.utility.json import JsonObject

from .corners import CHECKS, DRV, Corners, count, read_corners
from .pairing import PathIndex
from .paths import Preview, read_preview


def _constraints(sdc: JsonObject, metrics: JsonObject) -> dict:
    """Compare recorded SDC consumption evidence with the archived metric context."""
    result: dict = {"status": "missing", "targetFrequencyMHz": None, "sdcSha256": None}
    if sdc.get_str("availability") != "available":
        return result
    frequency = sdc.get_number("target_frequency_mhz")
    digest = sdc.get_str("sha256").lower()
    size = count(sdc.get("size_bytes"))
    if frequency is not None and frequency > 0:
        result["targetFrequencyMHz"] = frequency
    if re.fullmatch("[0-9a-f]{64}", digest):
        result["sdcSha256"] = digest
    if not size or not result["sdcSha256"] or not result["targetFrequencyMHz"]:
        result["status"] = "invalid"
        return result
    context = metrics.get_obj("context").get_obj("timing_constraints")
    conflicts = (
        "sdc_sha256" in context and context.get_str("sdc_sha256").lower() != digest
    ) or count(context.get("sdc_size_bytes", size)) != size
    for record in metrics.get_list("metrics"):
        metric = JsonObject(record)
        if metric.get_str("id") == "sta_target_frequency_mhz" and (
            metric.get_str("unit") != METRIC_REGISTRY["sta_target_frequency_mhz"][0]
            or metric.get_number("value") != frequency
        ):
            conflicts = True
    result["status"] = "conflict" if conflicts else "available"
    return result


def _actions(corners: Corners, preview: Preview, constraints: dict) -> list[str]:
    """Human checks supported by the evidence, never parameter patches or gate decisions."""
    actions = set()
    if not corners.complete or corners.conflict:
        actions.add("verify_corners")
    if constraints["status"] != "available":
        actions.add("inspect_sdc")
    if any((row[key] or 0) > 0 for row in corners.rows for key in DRV):
        actions.add("inspect_drv_loads")
    observed = set()
    for path in preview.samples:
        if path["slackNs"] >= 0:
            continue
        side = path["analysisType"]
        observed.add((path["corner"], side))
        if path["kind"] in ("input", "io"):
            actions.add("inspect_input_delay")
        if path["kind"] in ("output", "io"):
            actions.add("inspect_output_delay")
        if path["launchClock"] != path["captureClock"]:
            actions.add("inspect_clock_pair")
        if path["checkType"] in ("recovery", "removal"):
            actions.add("inspect_recovery_removal")
        if side == "hold":
            actions.add("inspect_hold_tradeoff")
        dominant = path["dominantStage"]
        if side == "setup" and dominant and dominant["delayNs"] > 0:
            if dominant["kind"] == "cell_arc":
                actions.add("trace_cell_delay")
            else:
                actions.add("inspect_net_delay")

    unexplained = any(
        (row[side + "Nvp"] or 0) > 0 and (row["corner"], side) not in observed
        for row in corners.rows
        for side in CHECKS
    )
    if (
        unexplained
        or preview.missing
        or preview.incomplete
        or preview.conflict
        or any(path["kind"] == "unknown" for path in preview.samples)
    ):
        actions.add("verify_path_coverage")
    return sorted(actions)


def _status(corners: Corners, preview: Preview | None, constraints: dict) -> str:
    if corners.conflict or (preview and preview.conflict) or constraints["status"] == "conflict":
        return "conflict"
    if not corners.rows:
        return "missing"
    if (
        not corners.complete
        or (preview and (preview.missing or preview.incomplete))
        or constraints["status"] != "available"
        or not corners.counts_available()
    ):
        return "partial"
    return "available"


def _report(corners: Corners, preview: Preview | None, constraints: dict, status: str) -> dict:
    paths, counts = (preview or Preview()).project()
    return {
        "status": status,
        "coverage": corners.coverage(),
        "setup": corners.check("setup"),
        "hold": corners.check("hold"),
        "drv": corners.drv(),
        "constraints": constraints,
        "corners": corners.rows,
        "paths": paths,
        "pathPreview": counts,
        "reviewActions": ([] if preview is None else _actions(corners, preview, constraints)),
    }


def _empty(status: str) -> dict:
    return _report(Corners(), None, _constraints(JsonObject(), JsonObject()), status)


def _read(ws: Workspace, index: PathIndex | None = None, *, summary_only: bool = False) -> dict:
    """Report corner-level facts and bounded example paths without invoking EDA."""
    step = ws.step(StepEnum.STA.value)
    if not step or step.get("state") in (
        StateEnum.Unstart.value,
        StateEnum.Pending.value,
        StateEnum.Skipped.value,
    ):
        return _empty("not_run")
    if step.get("state") != StateEnum.Success.value:
        return _empty("missing")
    folder = ws.step_dir(step)
    if folder is None or not ws.generation_ok(step):
        return _empty("stale")

    feature = folder / "feature"
    source = feature / "sta.step.json"
    data = JsonObject(ws.read_json(source, limit=MIB))
    if not data and any(
        item["code"] == "stale_artifact" and item["source"] == str(source) for item in ws.issues
    ):
        return _empty("stale")
    if data.get_obj("run").get("state", StateEnum.Success.value) != StateEnum.Success.value:
        ws.issue("sta_feature_stale", "sta.step", "sta")
        return _empty("stale")
    metrics = JsonObject(ws.read_json(folder / "analysis/qor_metrics.json", limit=2 * MIB))
    constraints = _constraints(data.get_obj("constraints").get_obj("sdc"), metrics)
    if constraints["status"] != "available":
        ws.issue("sta_sdc_" + constraints["status"], "sta.step", "sta")
    corners = read_corners(ws, feature, data.get_obj("sta"), metrics)
    preview = None if summary_only else read_preview(ws, feature, corners, index)
    status = _status(corners, preview, constraints)
    return _report(corners, preview, constraints, status)


def analyze_timing(
    ws: Workspace, *, reference: Workspace | None = None, summary_only: bool = False
) -> dict:
    """Check history using the same corner evidence as an interactive report.

    Summary-only reads skip all path files, path review actions and optional
    reference comparisons. Only the full view can identify path-only conflicts.
    """
    if summary_only or reference is None:
        return _read(ws, summary_only=summary_only)
    after, before = PathIndex(), PathIndex()
    active = _read(ws, after)
    baseline = _read(reference, before)
    active["paths"], active["comparison"] = after.compare(before, active, baseline)
    return active


__all__ = ["analyze_timing"]
