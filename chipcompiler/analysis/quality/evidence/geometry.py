"""Group reported layout markers without inferring a process-specific radius."""

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from heapq import nlargest
from math import isqrt
from operator import itemgetter

from chipcompiler.analysis.quality.evidence.values import MAX_SAFE_INTEGER
from chipcompiler.analysis.quality.reader import label, mapping

Box = tuple[int, int, int, int]
Group = tuple[str, str | None]
# Also cap CPU for adversarial detail files with many coincident intervals.
_MAX_INTERSECTION_TESTS = 2_000_000
_MAX_NETS = 8


def _box(raw: object) -> Box | None:
    if not isinstance(raw, list) or len(raw) != 4:
        return None
    coords = [v for v in raw if type(v) is int and abs(v) <= MAX_SAFE_INTEGER]
    if len(coords) != 4:
        return None
    x0, y0, x1, y1 = coords
    return (x0, y0, x1, y1) if x0 <= x1 and y0 <= y1 else None


def _name(value: object, names: dict[str, str], limit: int = 128) -> str | None:
    # Cache only within this report. Repeated long net names dominate large
    # short-circuit reports and must not keep an entire workspace alive.
    if not isinstance(value, str) or len(value) > limit:
        return None
    if value not in names:
        if not label(value, limit=limit):
            return None
        names[value] = value
    return names[value]


def _nets(raw: object, names: dict[str, str]) -> tuple[str, ...]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or len(raw) > _MAX_NETS:
        return ()
    # Do not report a partial set as a match if one of the names is unusable.
    nets = [name for net in raw if (name := _name(net, names, limit=1024))]
    return tuple(sorted(set(nets))) if len(nets) == len(raw) else ()


@dataclass(frozen=True, slots=True)
class Marker:
    rule: str
    layer: str | None
    bbox: Box | None
    nets: tuple[str, ...]

    @property
    def group(self) -> Group:
        return self.rule, self.layer


def marker(raw: object, *, drc: bool, names: dict[str, str]) -> Marker | None:
    row = mapping(raw)
    if not (rule := _name(row.get("type"), names)):
        return None
    if drc:
        shape = row.get("shape")
        if not isinstance(shape, list) or len(shape) < 5 or not (layer := _name(shape[4], names)):
            return None
        return Marker(rule, layer, _box(shape[:4]), _nets(row.get("net"), names))
    # LVS layer indices are not iDRC layer names. Do not guess a layer map.
    return Marker(rule, None, _box(row.get("bbox")), _nets(row.get("nets", row.get("net")), names))


def _overlap(a: Box, b: Box) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def related(markers: list[Marker], other: list[Marker]) -> list[int | None] | None:
    """Number of other check's markers with identical nets and overlapping DBU boxes."""
    by_nets: dict[tuple[str, ...], list[Box]] = defaultdict(list)
    for item in other:
        if item.bbox is not None and len(item.nets) >= 2:
            by_nets[item.nets].append(item.bbox)
    budget = _MAX_INTERSECTION_TESTS
    counts: list[int | None] = []
    for item in markers:
        box = item.bbox
        if box is None or not item.nets:
            counts.append(None)
            continue
        if len(item.nets) < 2:
            counts.append(0)
            continue
        candidates = by_nets.get(item.nets, ())
        budget -= len(candidates)
        if budget < 0:
            return None
        counts.append(sum(_overlap(box, candidate) for candidate in candidates))
    return counts


def _components(boxes: Counter[Box], budget: int) -> tuple[list[tuple[Box, int]], int]:
    """Connected components of closed boxes via a sweep over the left edge."""
    ordered = sorted(boxes)
    parent = list(range(len(ordered)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    # Partition the sweep line by observed vertical endpoints. This index
    # only reduces pair tests. Coordinates and the overlap predicate stay exact.
    endpoints = sorted({y for box in ordered for y in (box[1], box[3])})
    size = max(1, isqrt(len(endpoints)))
    cuts = endpoints[size::size]
    bands: dict[int, list[int]] = defaultdict(list)
    for i, box in enumerate(ordered):
        for band in range(bisect_right(cuts, box[1]), bisect_right(cuts, box[3]) + 1):
            active = bands[band]
            budget -= 1 + len(active)
            if budget < 0:
                return [], budget
            active = bands[band] = [j for j in active if ordered[j][2] >= box[0]]
            for j in active:
                if _overlap(ordered[j], box):
                    parent[root(j)] = i
            active.append(i)

    regions: dict[int, tuple[Box, int]] = {}
    for i, box in enumerate(ordered):
        group = root(i)
        prev, count = regions.get(group, (box, 0))
        bounds = (
            min(prev[0], box[0]),
            min(prev[1], box[1]),
            max(prev[2], box[2]),
            max(prev[3], box[3]),
        )
        regions[group] = bounds, count + boxes[box]
    return list(regions.values()), budget


def regions(markers: Iterable[Marker], *, limit: int) -> list[dict] | None:
    """Keep rule and layer populations separate, including duplicate markers."""
    groups: dict[Group, Counter[Box]] = defaultdict(Counter)
    for item in markers:
        if item.bbox is not None:
            groups[item.group][item.bbox] += 1
    budget = _MAX_INTERSECTION_TESTS
    rows: list[dict] = []
    for (rule, layer), boxes in groups.items():
        clusters, budget = _components(boxes, budget)
        if budget < 0:
            return None
        rows.extend(
            {"rule": rule, "layer": layer, "bbox": list(box), "count": count}
            for box, count in nlargest(limit, clusters, key=itemgetter(1))
        )
    return nlargest(limit, rows, key=itemgetter("count"))
