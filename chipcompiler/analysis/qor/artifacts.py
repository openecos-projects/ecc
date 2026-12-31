"""Current layout, routing and clock evidence from existing workspace artifacts."""

import csv
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from math import isfinite
from pathlib import Path
from typing import Protocol

from chipcompiler.analysis.qor.emir import EmirFacts as EmirFacts
from chipcompiler.analysis.qor.emir import read_emir_facts as read_emir_facts
from chipcompiler.analysis.qor.metric_registry import evidence_steps
from chipcompiler.analysis.qor.metrics_contract import step_metric_ids_unavailable
from chipcompiler.analysis.qor.physical import count
from chipcompiler.analysis.qor.triage import verified_route_overflow
from chipcompiler.data.artifacts.gds import missing_master_summary
from chipcompiler.data.artifacts.names import QOR_METRICS_PATH
from chipcompiler.data.artifacts.read import read_workspace_artifact
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StateEnum
from chipcompiler.utility.json import JsonObject, finite_number, json_read_object
from chipcompiler.utility.path import path_is_within


@dataclass(frozen=True)
class CoreEgrFacts:
    total_gcells: int
    core_gcells: int
    core_overflowed_gcells: int
    core_overflow_total: float
    core_overflow_max: float
    source_path: str


@dataclass(frozen=True)
class LayoutRouteFacts:
    prefiller_std_cell_area: float | None = None
    macro_area: float | None = None
    io_pad_area: float | None = None
    core_area: float | None = None
    die_area: float | None = None
    prefiller_source_path: str | None = None
    init_std_cell_area: float | None = None
    init_source_path: str | None = None
    route_signal_wirelength: float | None = None
    route_clock_wirelength: float | None = None
    route_pin_count: float | None = None
    route_net_count: float | None = None
    route_db_source_path: str | None = None

    @property
    def pad_limited(self) -> bool:
        pads, core, die = self.io_pad_area, self.core_area, self.die_area
        return (
            pads is not None
            and core is not None
            and (pads > core or (pads > 0 and die is not None and die > 2.5 * core))
        )


@dataclass(frozen=True)
class ClockSkewFacts:
    clock_skew_ns: float
    source: str
    source_path: str | None = None


def _number(data: JsonObject, key: str) -> float | None:
    n = finite_number(data.get(key))
    return n if n is not None and n >= 0 else None


def _read_db(root: Path, directory: Path, step: str) -> tuple[JsonObject, str | None]:
    feature = directory / "feature"
    if path_is_within(feature, root):
        preferred = feature / f"{step}.db.json"
        for path in dict.fromkeys([preferred, *sorted(feature.glob("*.db.json"))]):
            if path_is_within(path, root) and path.is_file():
                db = json_read_object(path)
                if db:
                    return db, path.relative_to(root).as_posix()
    return JsonObject({}), None


def read_layout_and_route_facts(
    workspace_root: Path, directories: StepDirectories, flow_states: Mapping[str, str]
) -> LayoutRouteFacts | None:
    final = evidence_steps(("placement", "cts", "routing"), flow_states)[::-1]
    initial = ("post_floorplan", "floorplan", "placement")

    @cache
    def database(step: str) -> tuple[JsonObject, str | None]:
        if flow_states.get(step) != StateEnum.Success.value:
            return JsonObject(), None
        return _read_db(workspace_root, directories.path(step), step)

    def first_logic(steps: tuple[str, ...]) -> tuple[JsonObject, str | None]:
        for step in steps:
            db, path = database(step)
            if _number(db.get_obj("Instances").get_obj("logic"), "area") is not None:
                return db, path
        return JsonObject(), None

    db, source = first_logic(final)
    init, init_source = first_logic(initial)
    route, route_source = database("routing")
    if not any((source, init_source, route_source)):
        return None
    instances = db.get_obj("Instances")
    layout = db.get_obj("Design Layout")
    nets = route.get_obj("Nets")

    def area(group: str) -> float | None:
        if group not in instances and "logic" in instances:
            return 0.0
        return _number(instances.get_obj(group), "area")

    return LayoutRouteFacts(
        prefiller_std_cell_area=area("logic"),
        macro_area=area("macros"),
        io_pad_area=area("iopads"),
        core_area=_number(layout, "core_area"),
        die_area=_number(layout, "die_area"),
        prefiller_source_path=source,
        init_std_cell_area=_number(init.get_obj("Instances").get_obj("logic"), "area"),
        init_source_path=init_source,
        route_signal_wirelength=_number(nets, "wire_len_signal"),
        route_clock_wirelength=_number(nets, "wire_len_clock"),
        route_pin_count=_number(nets, "num_pins"),
        route_net_count=_number(nets, "num_total"),
        route_db_source_path=route_source,
    )


def verified_congestion_counts(
    root: Path, directories: StepDirectories, metrics: dict, payloads: dict
) -> bool:
    """Cross-check the two reports only when a capacity trial is possible.

    Both files are derived from step names. A selector or path from a cached
    metric may confirm its identity but never decides what file to read.
    """
    la = metrics.get("route_la_total_overflow")
    drc = metrics.get("drc_count")
    if not la or la.value <= 0 or not drc or drc.value <= 1:
        return False
    for step, metric, selector in (
        ("routing", la, "/routing/LA/total_overflow"),
        ("drc", drc, "/drc/number"),
    ):
        name = Path("feature") / f"{step}.step.json"
        source = metric.source
        unavailable = step_metric_ids_unavailable(payloads.get(step), step)
        if (
            unavailable is None
            or metric.metric_id in unavailable
            or metric.step != step
            or metric.unit != "count"
            or source.get("kind") != "feature"
            or source.get("path") != name.as_posix()
            or source.get("selector") != selector
        ):
            return False
        folder = directories.path(step)
        path = folder / name
        cache = folder / QOR_METRICS_PATH
        request = folder / "req.json"
        if not path_is_within(folder, root) or not path_is_within(request, folder):
            return False
        try:
            if not path_is_within(path, folder) or not path_is_within(cache, folder):
                return False
            if (
                request.is_file()
                and min(path.stat().st_mtime_ns, cache.stat().st_mtime_ns)
                < request.stat().st_mtime_ns
            ):
                return False
        except OSError:
            return False
        payload = read_workspace_artifact(folder, path, 2 * 1024 * 1024).data
        if not payload or payload.get("step", step) != step:
            return False
        if "run" in payload and JsonObject(payload["run"]).get("state") != StateEnum.Success:
            return False
        if step == "routing":
            if verified_route_overflow(payload, la.value) is None:
                return False
        elif count(JsonObject(payload.get("drc")).get("number")) != drc.value:
            return False
    return True


def workspace_params(root: Path) -> JsonObject:
    path = root / "home/params.toml"
    if path_is_within(path, root):
        try:
            with path.open("rb") as stream:
                return JsonObject(tomllib.load(stream)).get_obj("params")
        except (OSError, ValueError):
            pass
    return JsonObject({})


def _core_bounds(
    root: Path, dw: float, dh: float, cw: float, ch: float
) -> tuple[float, float, float, float]:
    core = workspace_params(root).get_obj("core")
    for key in ("bounding_box", "margin"):
        raw = core.get(key)
        if key == "margin" and finite_number(raw) is not None:
            raw = [raw] * 4
        if isinstance(raw, list) and len(raw) == 4:
            left, bottom, right, top = (finite_number(v) for v in raw)
            if left is None or bottom is None or right is None or top is None:
                continue
            if key == "margin":
                right, top = dw - right, dh - top
            if right > left and top > bottom:
                return left, bottom, right, top
    return (dw - cw) / 2, (dh - ch) / 2, (dw + cw) / 2, (dh + ch) / 2


def read_core_egr_facts(
    workspace_root: Path,
    directories: StepDirectories,
    flow_states: Mapping[str, str],
    egr_csv_relpath: str | Path | None,
) -> CoreEgrFacts | None:
    if flow_states.get("placement") != StateEnum.Success.value:
        return None
    relative = Path(egr_csv_relpath or "feature/egr_congestion_map/place_egr_union_overflow.csv")
    if relative.is_absolute() or "\x00" in str(relative):
        return None
    directory = directories.path("placement")
    path = (
        workspace_root / relative
        if relative.parts[:1] == (directory.name,)
        else directory / relative
    )
    db_path = directory / "feature/placement.db.json"
    if not all(path_is_within(p, workspace_root) and p.is_file() for p in (path, db_path)):
        return None
    layout = json_read_object(db_path).get_obj("Design Layout")
    dw, dh, cw, ch = (
        _number(layout, key + "_bounding_" + axis)
        for key in ("die", "core")
        for axis in ("width", "height")
    )
    if not dw or not dh or not cw or not ch:
        return None
    left, bottom, right, top = _core_bounds(workspace_root, dw, dh, cw, ch)
    try:
        with path.open(newline="") as stream:
            ny = sum(1 for _ in stream)
            stream.seek(0)
            nx = core = overflowed = 0
            total = peak = 0.0
            for r, row in enumerate(csv.reader(stream)):
                if r == 0:
                    nx = len(row)
                if not nx or len(row) != nx:
                    return None
                inside_y = bottom <= (ny - r - 0.5) * dh / ny <= top
                for c, cell in enumerate(row):
                    value = float(cell)
                    if not isfinite(value) or value < 0:
                        return None
                    if inside_y and left <= (c + 0.5) * dw / nx <= right:
                        core += 1
                        overflowed += value > 0
                        total += value
                        peak = max(peak, value)
    except (ValueError, OSError, csv.Error):
        return None
    if not core or not isfinite(total):
        return None
    return CoreEgrFacts(
        nx * ny, core, overflowed, total, peak, path.relative_to(workspace_root).as_posix()
    )


class ClockMetric(Protocol):
    @property
    def value(self) -> float: ...


def read_clock_skew_facts(
    workspace_root: Path,
    directories: StepDirectories,
    flow_states: Mapping[str, str],
    metrics: Mapping[str, ClockMetric | float],
) -> ClockSkewFacts | None:
    record = metrics.get("cts_worst_optimized_skew_ns")
    raw = record.value if record is not None and not isinstance(record, (int, float)) else record
    skew = finite_number(raw)
    if skew is not None and skew >= 0:
        return ClockSkewFacts(skew, "cts")
    feature = directories.path("sta") / "feature"
    if flow_states.get("sta") != StateEnum.Success.value or not path_is_within(
        feature, workspace_root
    ):
        return None
    worst = None
    for path in sorted(feature.rglob("timing_paths.json")):
        if not path_is_within(path, workspace_root):
            continue
        data = json_read_object(path)
        for group in ("setup", "hold", "paths"):
            rows = data.get(group)
            if not isinstance(rows, list):
                continue
            for row in rows:
                item = JsonObject(row)
                clock = item.get_str("launch_clock")
                if (
                    (group == "paths" and item.get("analysis_type") not in ("setup", "hold"))
                    or not clock
                    or clock != item.get("capture_clock")
                    or item.get("launch_clock_virtual")
                    or item.get("capture_clock_virtual")
                ):
                    continue
                a, b = (
                    _number(item, side + "_clock_network_delay_ns")
                    for side in ("launch", "capture")
                )
                if a and b and (worst is None or abs(a - b) > worst.clock_skew_ns):
                    worst = ClockSkewFacts(
                        abs(a - b), "sta_paths", path.relative_to(workspace_root).as_posix()
                    )
    return worst


def read_missing_master_summary(
    directories: StepDirectories, flow_states: Mapping[str, str], design: str
) -> str | None:
    """Prefer the final stream-out over intermediate Filler evidence."""
    for step in ("harden", "filler"):
        if flow_states.get(step) != StateEnum.Success.value:
            continue
        metadata = directories.path(step) / "output" / f"{design}_{step}.merge.json"
        if path_is_within(metadata, directories.root) and metadata.is_file():
            return missing_master_summary(metadata)
    return None
