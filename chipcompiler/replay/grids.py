"""Lossless arithmetic runs of identical, canonically keyed grid shapes."""

import json
from collections import defaultdict


def canonical_shape_key(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    h = 14695981039346656037
    for byte in raw:
        h = ((h ^ byte) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return f"g:{obj['kind']}:{h:016x}:0"


def grid_object(grid, coord):
    axis = grid["axis"]
    lo, hi, pad, width = (grid[k] for k in ("span_lo", "span_hi", "bbox_pad", "width"))

    def point(along, varying):
        return [varying, along] if axis else [along, varying]

    obj = {k: grid[k] for k in ("kind", "name", "layer") if grid.get(k) is not None}
    if grid["has_segment"]:
        obj["segment"] = {"begin": point(lo, coord), "end": point(hi, coord), "width": width}
        obj["bbox"] = point(lo - pad, coord - pad) + point(hi + pad, coord + pad)
    else:
        obj["bbox"] = point(lo, coord) + point(hi, coord + width)
    return obj


def descriptor(obj):
    lx, ly, hx, hy = obj["bbox"]
    axis = int(hy - ly > hx - lx)
    segment = obj.get("segment")
    if segment is not None:
        if not isinstance(segment, dict) or segment.keys() != {"begin", "end", "width"}:
            return
        a, b = segment["begin"], segment["end"]
        if not all(isinstance(p, list) and len(p) == 2 for p in (a, b)):
            return
        if not all(type(v) is int for v in (*a, *b, segment["width"])):
            return
        axis = int(a[0] == b[0])
        lo, hi, coord = a[axis], b[axis], a[1 - axis]
        pad, width = lo - obj["bbox"][axis], segment["width"]
    else:
        lo, hi, coord = obj["bbox"][axis], obj["bbox"][2 + axis], obj["bbox"][1 - axis]
        pad, width = 0, obj["bbox"][3 - axis] - coord
    grid = dict(
        kind=obj["kind"],
        name=obj.get("name"),
        layer=obj.get("layer"),
        axis=axis,
        has_segment=int(segment is not None),
        span_lo=lo,
        span_hi=hi,
        width=width,
        bbox_pad=pad,
    )
    if lo <= hi and 0 <= width < 2**63 and 0 <= pad < 2**63 and grid_object(grid, coord) == obj:
        return grid, coord


def extract_regular_grids(objects: dict[str, dict]) -> tuple[list[dict], dict[str, dict]]:
    groups = defaultdict(list)
    for key, obj in objects.items():
        if obj["kind"] not in {"track_grid", "gcell_grid", "row"} or not key.startswith("g:"):
            continue
        item = descriptor(obj)
        if item and key == canonical_shape_key(obj):
            grid, coord = item
            groups[tuple(grid.items())].append((coord, key))
    if not groups:
        return [], objects
    remaining = objects.copy()
    grids = []
    for fields, items in groups.items():
        items.sort()
        i = 0
        while i + 3 < len(items):
            pitch = items[i + 1][0] - items[i][0]
            end = i + 2
            while (
                end < len(items)
                and items[end][0] - items[end - 1][0] == pitch
                and end - i < 10_000_000
            ):
                end += 1
            if end - i >= 4 and 0 < pitch < 2**63:
                grids.append(dict(fields, origin=items[i][0], pitch=pitch, count=end - i))
                for _, key in items[i:end]:
                    del remaining[key]
                i = end
            else:
                i = end - 1
    return grids, remaining
