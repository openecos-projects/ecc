"""Relate final markers to the pre-route EGR grid using recorded DBU coordinates.

Grid rows may be stored from top to bottom and edge cells need not be uniform.
A coincident marker is a spatial observation, not a causal attribution.
"""

import json
import math
import struct
from array import array
from bisect import bisect_right
from dataclasses import dataclass

from chipcompiler.analysis.quality.evidence.geometry import Box
from chipcompiler.analysis.quality.evidence.stages import database, published, step_metrics
from chipcompiler.analysis.quality.evidence.values import amount
from chipcompiler.analysis.quality.files import MIB
from chipcompiler.analysis.quality.reader import Workspace, label, mapping, quantity
from chipcompiler.data.artifacts.geometry import HEADER, MAX_METADATA
from chipcompiler.data.types import StepEnum

_CELL = struct.Struct("<IIiiiid")
_DISPLAY = "feature/egr_congestion_map/place_egr_union_overflow.gdisplay"


@dataclass(frozen=True)
class Frame:
    dbu: int | None = None
    design: str | None = None
    width: int | None = None
    height: int | None = None

    def matches(self, other: "Frame") -> bool:
        return bool(self.dbu and self.design and self.width and self.height and self == other)


def frame(ws: Workspace, step: str) -> Frame:
    db = database(ws, step)
    layout = mapping(db.get("Design Layout"))
    design = label(mapping(db.get("Design Information")).get("design_name"))
    dbu = quantity(layout.get("design_dbu")) or None

    def span(key: str) -> int | None:
        value = amount(layout.get(key))
        return round(value * dbu) if value and dbu else None

    return Frame(dbu, design, span("die_bounding_width"), span("die_bounding_height"))


@dataclass(frozen=True)
class Axis:
    starts: list[int]
    end: int
    indices: list[int]

    def locate(self, coordinate: int) -> int | None:
        index = bisect_right(self.starts, coordinate) - 1
        return self.indices[index] if index >= 0 and coordinate < self.end else None


def _axis(intervals: dict[int, tuple[int, int]], span: int | None) -> Axis | None:
    indices = sorted(intervals, key=intervals.__getitem__)
    bounds = [intervals[i] for i in indices]
    if bounds[-1][1] - bounds[0][0] != span:
        return None
    if any(a[1] != b[0] for a, b in zip(bounds, bounds[1:], strict=False)):
        return None
    return Axis([pair[0] for pair in bounds], bounds[-1][1], indices)


@dataclass
class Grid:
    frame: Frame
    x: Axis
    y: Axis
    values: array
    overflow_cells: int

    def at(self, box: Box | None) -> float | None:
        if box is None:
            return None
        column = self.x.locate((box[0] + box[2]) // 2)
        row = self.y.locate((box[1] + box[3]) // 2)
        if column is None or row is None:
            return None
        return self.values[row * len(self.x.starts) + column]


def _decode(data: bytes, layout: Frame, metrics: dict) -> Grid | None:
    if len(data) < HEADER.size:
        return None
    magic, version, encoding, size, stride, count, index = HEADER.unpack_from(data)
    offset = HEADER.size + size
    if (
        magic != b"ECOSDSP1"
        or version != 1
        or encoding != 1
        or index
        or stride != _CELL.size
        or size > MAX_METADATA
        or len(data) != offset + count * stride
    ):
        return None
    try:
        meta = mapping(json.loads(data[HEADER.size : offset]))
    except (ValueError, RecursionError):
        return None
    rows, cols = quantity(meta.get("rows")), quantity(meta.get("columns"))
    if (
        not rows
        or not cols
        or count != rows * cols
        or meta.get("kind") != "map"
        or meta.get("key") != "egr_congestion_map:place_egr_union_overflow"
        or meta.get("coordinate_unit") != "dbu"
    ):
        return None

    xs: dict[int, tuple[int, int]] = {}
    ys: dict[int, tuple[int, int]] = {}
    values = array("d", [math.nan]) * count
    for row, col, left, bottom, right, top, v in _CELL.iter_unpack(memoryview(data)[offset:]):
        if (
            row >= rows
            or col >= cols
            or not math.isfinite(v)
            or v < 0
            or left >= right
            or bottom >= top
            or not math.isnan(values[row * cols + col])
            or xs.setdefault(col, (left, right)) != (left, right)
            or ys.setdefault(row, (bottom, top)) != (bottom, top)
        ):
            return None
        values[row * cols + col] = v

    x, y = _axis(xs, layout.width), _axis(ys, layout.height)
    if not x or not y:
        return None
    if sum(values) != metrics.get("place_congestion_egr_overflow_total") or max(
        values
    ) != metrics.get("place_congestion_egr_overflow_max"):
        return None
    return Grid(layout, x, y, values, sum(v > 0 for v in values))


def read_grid(ws: Workspace) -> Grid | None:
    step = StepEnum.PLACEMENT
    directory = published(ws, step)
    record = ws.step(step)
    if not directory or not record:
        return None
    data = ws.read_bytes(directory / _DISPLAY, limit=8 * MIB)
    grid = _decode(data, frame(ws, step), step_metrics(ws, record, {})) if data else None
    if not grid:
        ws.issue("egr_map_unavailable", "feature", step)
    return grid
