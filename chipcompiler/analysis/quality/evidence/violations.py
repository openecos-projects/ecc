"""Independent final DRC and LVS counts, bounded drill-downs and spatial evidence."""

from collections import Counter
from dataclasses import dataclass

from chipcompiler.analysis.qor.physical import lvs_count
from chipcompiler.analysis.quality.evidence.congestion import Frame, Grid, frame, read_grid
from chipcompiler.analysis.quality.evidence.details import MAX_MARKERS, decode
from chipcompiler.analysis.quality.evidence.geometry import Group, Marker, marker, regions, related
from chipcompiler.analysis.quality.evidence.stages import published, supported
from chipcompiler.analysis.quality.evidence.values import MAX_ROWS
from chipcompiler.analysis.quality.files import MIB
from chipcompiler.analysis.quality.reader import Workspace, label, mapping, quantity
from chipcompiler.data.types import StepEnum

# Transfer and processing limits. An omitted marker must never reduce the total.
_SAMPLE_LIMIT = 12


@dataclass
class Check:
    step: str
    total: int | None
    frame: Frame
    detail: str
    groups: Counter[Group]
    markers: list[Marker]


def _distribution(data: dict, *, drc: bool) -> Counter[Group]:
    groups: Counter[Group] = Counter()
    if drc:
        for rule, row in mapping(data.get("distribution")).items():
            for layer, value in mapping(mapping(row).get("layers")).items():
                n = quantity(mapping(value).get("number"))
                if label(rule) and label(layer) and n:
                    groups[rule, layer] = n
    else:
        for rule, value in mapping(data.get("violation_summary")).items():
            n = quantity(value)
            if label(rule) and n:
                groups[rule, None] = n
    return groups


def _detail(ws: Workspace, step: str, reference: object, names: dict[str, str]) -> dict:
    # These filenames are fixed by the emitter. Never follow a path supplied by the report.
    stem = "drc_violations" if step == StepEnum.DRC else "lvs_detail"
    allowed = (f"feature/{stem}.json.gz", f"feature/{stem}.json")
    directory = published(ws, step)
    if directory is not None and isinstance(reference, str) and reference in allowed:
        data = ws.read_bytes(directory / reference, limit=8 * MIB)
        if data:
            artifact = decode(
                data, compressed=reference.endswith(".gz"), drc=step == StepEnum.DRC, names=names
            )
            if artifact:
                return supported(ws, step, artifact)
    ws.issue("detail_unavailable", "feature", step)
    return {}


def _total(data: dict, *, drc: bool) -> int | None:
    if drc:
        return quantity(data.get("number"))
    # Preserve the canonical complete-list fallback for legacy LVS. A preview
    # (including an empty, truncated preview) is never a count.
    if "violation_count" not in data and "lvs" in data:
        return None
    result = lvs_count(data)
    return quantity(result[0]) if result else None


def _read(
    ws: Workspace, step: str, feature: dict, names: dict[str, str], *, summary_only: bool
) -> Check:
    drc = step == StepEnum.DRC
    data = supported(ws, step, feature.get(step, feature))
    if not data:
        return Check(step, None, Frame(), "unknown", Counter(), [])
    total = _total(data, drc=drc)
    groups = _distribution(data, drc=drc)
    if total is None:
        ws.issue("violation_total_unknown", "feature", step)
    if summary_only:
        # Historical samples need the independently reported count and its
        # consistency with published aggregates. Never decode a preview as a count.
        status = "unknown" if total is None else "summary"
        preview = data.get("violations")
        if total is not None and (
            sum(groups.values()) > total or (isinstance(preview, list) and len(preview) > total)
        ):
            status = "conflict"
            ws.issue("violation_count_conflict", "feature", step)
        return Check(step, total, Frame(), status, groups, [])
    layout = frame(ws, step)
    reference = feature.get("detail_artifact", data.get("detail_artifact"))
    artifact: dict = {}
    if total is not None and total > MAX_MARKERS:
        ws.issue("marker_limit", "feature", step)
    elif reference is not None:
        artifact = _detail(ws, step, reference, names)
    source = artifact or data
    rows = source.get("violations")
    if not isinstance(rows, list):
        rows = []
    preview = (
        len(rows) > MAX_MARKERS
        or source.get("violations_complete", True) is not True
        or any(
            source.get(flag)
            for flag in ("truncated", "violations_truncated", "is_truncated", "sampled")
        )
    )
    parsed = rows if artifact else [marker(row, drc=drc, names=names) for row in rows[:MAX_MARKERS]]
    markers = [item for item in parsed if isinstance(item, Marker)]
    if len(markers) < len(rows):
        ws.issue("marker_limit" if len(rows) > MAX_MARKERS else "marker_invalid", "feature", step)

    observed = Counter(item.group for item in markers)
    explicit = quantity(artifact.get("violation_count"))
    conflict = total is not None and (
        len(rows) > total
        or sum(groups.values()) > total
        or (explicit is not None and explicit != total)
        or (bool(artifact) and not preview and len(rows) != total)
        or (bool(groups) and sum(groups.values()) == total and bool(observed - groups))
    )
    if conflict:
        detail = "conflict"
        ws.issue("violation_count_conflict", "feature", step)
    elif not preview and total == len(markers):
        detail = "complete"
        groups = observed
    elif markers:
        detail = "preview"
    elif total is not None:
        detail = "summary"
    else:
        detail = "unknown"
    if total and not layout.dbu:
        ws.issue("layout_scale_unknown", "feature", step)
    return Check(step, total, layout, detail, groups, markers)


def _correlate(ws: Workspace, check: Check, other: Check) -> list[int | None]:
    if (
        check.detail == other.detail == "complete"
        and check.frame.matches(other.frame)
        and all(item.bbox and item.nets for item in other.markers)
    ):
        counts = related(check.markers, other.markers)
        if counts is not None:
            return counts
        ws.issue("intersection_limit", "feature", check.step)
    return [None] * len(check.markers)


def _report(ws: Workspace, check: Check, other: Check) -> dict:
    counts = _correlate(ws, check, other)
    matched: Counter[Group] = Counter()
    unknown: set[Group] = set()
    choices: dict[Group, int] = {}
    for i, (item, n) in enumerate(zip(check.markers, counts, strict=True)):
        key = item.group
        if n is None:
            unknown.add(key)
        elif n:
            matched[key] += 1
        if key not in choices or (n or 0) > (counts[choices[key]] or 0):
            choices[key] = i
    groups = []
    selected: list[int] = []
    for key, n in check.groups.most_common(MAX_ROWS):
        rule, layer = key
        groups.append(
            {
                "rule": rule,
                "layer": layer,
                "count": n,
                "relatedCount": (
                    matched[key] if check.detail == "complete" and key not in unknown else None
                ),
            }
        )
        if key in choices and len(selected) < _SAMPLE_LIMIT:
            selected.append(choices[key])
    # Maximize coverage of distinct rule/layer groups before filling the preview.
    for i in range(min(_SAMPLE_LIMIT, len(check.markers))):
        if len(selected) == _SAMPLE_LIMIT:
            break
        if i not in selected:
            selected.append(i)
    samples = []
    for i in selected:
        item = check.markers[i]
        samples.append(
            {
                "rule": item.rule,
                "layer": item.layer,
                "bbox": list(item.bbox) if item.bbox is not None else None,
                "nets": list(item.nets),
                "relatedCount": counts[i],
            }
        )
    hotspots = regions(check.markers, limit=_SAMPLE_LIMIT) if check.markers else []
    if hotspots is None:
        ws.issue("region_limit", "feature", check.step)
    return {
        "total": check.total,
        "detail": check.detail,
        "dbuPerMicron": check.frame.dbu,
        "inspected": len(check.markers),
        "truncated": (
            check.detail in ("summary", "preview", "conflict")
            or len(check.markers) > len(samples)
            or len(check.groups) > len(groups)
            or hotspots is None
        ),
        "groups": groups,
        "regions": hotspots or [],
        "samples": samples,
    }


def _placement(ws: Workspace, grid: Grid, check: Check, report: dict) -> None:
    if not grid.frame.matches(check.frame):
        ws.issue("layout_frame_mismatch", "feature", check.step)
        return
    values = [value for item in check.markers if (value := grid.at(item.bbox)) is not None]
    if len(values) < len(check.markers):
        ws.issue("marker_location_partial", "feature", check.step)
    if not values:
        return
    report["placement"] = {
        "mapped": len(values),
        "overflow": sum(value > 0 for value in values),
        "cells": len(grid.values),
        "overflowCells": grid.overflow_cells,
    }
    for sample in report["samples"]:
        sample["placementOverflow"] = grid.at(sample["bbox"])


def violations(ws: Workspace, drc_data: dict, lvs_data: dict, *, summary_only: bool) -> dict:
    names: dict[str, str] = {}
    drc = _read(ws, StepEnum.DRC, drc_data, names, summary_only=summary_only)
    lvs = _read(ws, StepEnum.LVS, lvs_data, names, summary_only=summary_only)
    names.clear()
    results = {"drc": _report(ws, drc, lvs), "lvs": _report(ws, lvs, drc)}
    complete = [c for c in (drc, lvs) if c.markers and c.detail == "complete"]
    if complete and drc.detail == lvs.detail == "complete" and not drc.frame.matches(lvs.frame):
        ws.issue("layout_frame_mismatch", "feature")
    if complete and (grid := read_grid(ws)):
        for check in complete:
            _placement(ws, grid, check, results[check.step])
    return results
