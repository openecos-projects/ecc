"""Bounded, source-precision STA path evidence. No chip-wide inference from samples."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.analysis.quality.files import MIB
from chipcompiler.analysis.quality.reader import Workspace, label
from chipcompiler.data.artifacts.names import STA_TIMING_PATHS_FILENAME
from chipcompiler.utility.json import JsonObject, finite_number

from .corners import CHECKS, Corners, count, nanoseconds
from .pairing import PathIndex, by_slack, examples

MAX_PATHS = 16
MAX_GROUPS = 32
MAX_SAMPLES = 4096
MAX_PATH_BYTES = 2 * MIB


def _kind(stages: list[dict], start: str, end: str) -> str:
    # A register path can begin at a clock pin before its Q arc. Match the
    # actual reported endpoints instead of guessing from RTL or clock names.
    if not stages or stages[-1].get("pin") != end:
        return "unknown"
    source = next((s.get("instance") for s in stages if s.get("pin") == start), None)
    sink = stages[-1].get("instance")
    if not isinstance(source, str) or not isinstance(sink, str):
        return "unknown"
    if not source:
        return "input" if sink else "io"
    return "internal" if sink else "output"


def _delays(stages: list[dict]) -> dict:
    totals: dict[str, float | None] = {}
    dominant = None
    for stage in stages:
        kind = stage.get("kind")
        if kind not in ("cell_arc", "net_arc"):
            continue
        delay = finite_number(stage.get("incremental_delay_ns"))
        total = totals.get(kind, 0.0)
        totals[kind] = None if delay is None or total is None else total + delay
        if delay is not None and (dominant is None or delay > dominant["delayNs"]):
            dominant = {
                "kind": kind,
                "instance": label(stage.get("instance"), limit=1024),
                "pin": label(stage.get("pin"), limit=1024),
                "cell": label(stage.get("cell"), limit=256),
                "delayNs": delay,
            }
    return {
        "cellDelayNs": finite_number(totals.get("cell_arc")),
        "netDelayNs": finite_number(totals.get("net_arc")),
        "dominantStage": dominant,
    }


def _sample(corner: str, item: JsonObject) -> dict | None:
    labels = {
        "id": label(item.get("path_id"), limit=256),
        "checkType": label(item.get("check_type"), limit=256),
        "pathGroup": label(item.get("path_group"), limit=256),
        "startPoint": label(item.get("start_point"), limit=256),
        "endPoint": label(item.get("end_point"), limit=256),
        "launchClock": label(item.get("launch_clock"), limit=256),
        "captureClock": label(item.get("capture_clock"), limit=256),
    }
    side = item.get_str("analysis_type")
    slack = item.get_number("slack_ns")
    stages = item.get("stages")
    if (
        side not in CHECKS
        or slack is None
        or not all(labels.values())
        or not isinstance(stages, list)
        or not all(isinstance(s, dict) for s in stages)
    ):
        return None
    launch = item.get_number("launch_clock_network_delay_ns")
    capture = item.get_number("capture_clock_network_delay_ns")
    delta = None if launch is None or capture is None else finite_number(capture - launch)
    return {
        **labels,
        "corner": corner,
        "analysisType": side,
        "slackNs": slack,
        "kind": _kind(stages, item["start_point"], item["end_point"]),
        "arrivalNs": item.get_number("arrival_ns"),
        "requiredNs": item.get_number("required_ns"),
        "cpprNs": item.get_number("cppr_ns"),
        "clockDeltaNs": delta,
        **_delays(stages),
    }


def _groups(ordered: list[dict]) -> list[dict]:
    keys = ("analysisType", "pathGroup", "launchClock", "captureClock")
    grouped: dict[tuple, list[dict]] = defaultdict(list)
    for path in ordered:
        grouped[tuple(path[key] for key in keys)].append(path)
    return [
        {
            **dict(zip(keys, group, strict=True)),
            "count": len(paths),
            "uniqueEndpoints": len({p["endPoint"] for p in paths}),
            "worstSlackNs": paths[0]["slackNs"],
            "worstCorner": paths[0]["corner"],
        }
        for group, paths in grouped.items()
    ]


@dataclass
class Preview:
    samples: list[dict] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    incomplete: bool = False
    conflict: bool = False

    def project(self) -> tuple[list[dict], dict]:
        ordered = sorted(self.samples, key=by_slack)
        paths = examples(ordered, MAX_PATHS)
        groups = _groups(ordered)
        return paths, {
            "total": len(ordered),
            "returned": len(paths),
            "uniqueEndpoints": len({p["endPoint"] for p in ordered}),
            "uniqueViolatingEndpoints": len({p["endPoint"] for p in ordered if p["slackNs"] < 0}),
            "truncated": self.incomplete or len(ordered) > len(paths),
            "sourceLimited": bool(ordered),
            "missingCorners": self.missing,
            "groups": groups[:MAX_GROUPS],
            "groupsTruncated": len(groups) > MAX_GROUPS,
        }

    def add(self, name: str, raw: JsonObject, row: dict, index: PathIndex | None) -> None:
        if (
            type(raw.get("schema_version")) is not int
            or raw["schema_version"] != 1
            or raw.get_str("corner") != name
            or not nanoseconds(raw)
            or count(raw.get("path_limit")) is None
            or not raw.get_list("paths")
        ):
            self.missing.append(name)
            return
        records = raw.get_list("paths")
        # Duplicate native IDs cannot be linked to a unique viewer object.
        identifiers = Counter(JsonObject(item).get_str("path_id") for item in records)
        previous_count = len(self.samples)
        for item in records:
            if len(self.samples) == MAX_SAMPLES:
                self.incomplete = True
                break
            record = JsonObject(item)
            path = _sample(name, record)
            if not path or identifiers[path["id"]] != 1:
                self.incomplete = True
                continue
            self.samples.append(path)
            if index is not None:
                index.add(path, record, raw)
            side = path["analysisType"]
            # Negative raw slack refutes a clean count for that check, but a
            # positive preview cannot disprove violations elsewhere.
            if path["slackNs"] < 0 and row.get(side + "Nvp") == 0:
                self.conflict = True
        if len(self.samples) == previous_count:
            self.missing.append(name)


def read_preview(
    ws: Workspace, feature: Path, corners: Corners, index: PathIndex | None
) -> Preview:
    preview = Preview(incomplete=corners.truncated)
    rows = {row["corner"]: row for row in corners.rows}
    for name in corners.names:
        if len(preview.samples) == MAX_SAMPLES:
            preview.missing.append(name)
            preview.incomplete = True
            continue
        path = feature / name / STA_TIMING_PATHS_FILENAME
        data = ws.read_json(path, limit=MAX_PATH_BYTES)
        preview.add(name, JsonObject(data), rows.get(name, {}), index)
        if name in preview.missing and (data is not None or path in ws.files(path.parent)):
            ws.issue("sta_path_unreadable", f"feature/{name}/{path.name}", "sta")
    if preview.missing or preview.incomplete:
        ws.issue("sta_path_preview_incomplete", "timing_paths", "sta")
    if preview.conflict:
        ws.issue("sta_path_conflict", "timing_paths", "sta")
    return preview
