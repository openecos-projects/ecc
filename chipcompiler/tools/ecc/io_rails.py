"""Extract analysis-only, straight IO conductors from the matching merged GDS."""

import math
import re
from pathlib import Path
from typing import NamedTuple

from chipcompiler.data import EccStep, Workspace

from .gds_provenance import verified_filler_merge


def _drawing_layer(mapping: Path, layer: str) -> tuple[int, int]:
    pairs = set()
    for line in mapping.read_text().splitlines():
        fields = line.split("#", 1)[0].split()
        if fields[:2] == [layer, "drawing"] and len(fields) >= 4:
            pairs.add((int(fields[2]), int(fields[3])))
    if len(pairs) != 1:
        raise ValueError(f"Expected one GDS drawing layer for IO rail {layer}")
    return pairs.pop()


def _grid(value: float, dbu: float) -> int:
    units = value / dbu
    if not math.isfinite(units) or abs(units - round(units)) > 1e-6:
        raise ValueError(f"IO rail coordinate {value} is off the GDS grid")
    return round(units)


def _rail_box(metal, bounds, x: int, y: int, width: int):
    """Stop at the first missing metal anywhere across the band on either side."""
    import klayout.db as db

    if width <= 0 or width % 2:
        raise ValueError("IO rail width must be a positive even number of GDS grid units")
    x_edge = min(x - bounds.left, bounds.right - x)
    y_edge = min(y - bounds.bottom, bounds.top - y)
    if min(x_edge, y_edge) < 0 or x_edge == y_edge:
        raise ValueError("IO source must lie on one unambiguous chip side")
    vertical = x_edge < y_edge
    normal, along = (x, y) if vertical else (y, x)
    lo, hi = (bounds.bottom, bounds.top) if vertical else (bounds.left, bounds.right)
    inner, outer = normal - width // 2, normal + width // 2

    def band(start: int, end: int):
        return db.Box(inner, start, outer, end) if vertical else db.Box(start, inner, end, outer)

    for gap in (db.Region(band(lo, hi)) - metal).each():
        box = gap.bbox()
        a, b = (box.bottom, box.top) if vertical else (box.left, box.right)
        if b <= along:
            lo = max(lo, b)
        elif a >= along:
            hi = min(hi, a)
        else:
            raise ValueError("IO source lacks full-width GDS metal")
    box = band(lo, hi)
    if not lo < along < hi or hi - lo <= width or not (db.Region(box) - metal).is_empty():
        raise ValueError("No continuous GDS rail at IO source")
    return box


class _Contact(NamedTuple):
    x: int
    y: int
    layer: str
    net: str


def _verify_terminal(layout, mapping: Path, core: _Contact, rail: _Contact, width: int) -> None:
    """Only treat two contacts as one ideal pad when local metal and cuts connect them."""
    import klayout.db as db

    def metal_number(name: str) -> int:
        match = re.fullmatch(r"MET([1-9][0-9]*)", name)
        if not match:
            raise ValueError(f"Dual-contact IO pads require METn/VIAn layer mapping, got {name}")
        return int(match[1])

    if core.net != rail.net:
        raise ValueError("IO rail and core contact refer to different nets")
    levels = max(metal_number(core.layer), metal_number(rail.layer))
    area = db.Box(db.Point(core.x, core.y), db.Point(rail.x, rail.y)).enlarged(2 * width)
    extractor = db.LayoutToNetlist("PAD", layout.dbu)

    def register(layer: str):
        idx = layout.find_layer(*_drawing_layer(mapping, layer))
        if idx is None:
            raise ValueError(f"Missing layer for IO pad connectivity: {layer}")
        region = db.Region(layout.top_cell().begin_shapes_rec_touching(idx, area)) & db.Region(area)
        extractor.register(region, layer)
        extractor.connect(region)
        return region

    metals = {f"MET{i}": register(f"MET{i}") for i in range(1, levels + 1)}
    for i in range(1, levels):
        cut = register(f"VIA{i}")
        extractor.connect(metals[f"MET{i}"], cut)
        extractor.connect(cut, metals[f"MET{i + 1}"])
    extractor.extract_netlist()
    first = extractor.probe_net(metals[core.layer], db.Point(core.x, core.y))
    second = extractor.probe_net(metals[rail.layer], db.Point(rail.x, rail.y))
    if first is None or second is None or first.cluster_id != second.cluster_id:
        raise ValueError(f"IO rail is disconnected from its core pad contact on {rail.net}")


def _contacts(ploc: Path, dbu: float) -> dict[str, _Contact]:
    contacts = {}
    for row in ploc.read_text().splitlines():
        fields = row.split("#", 1)[0].split()
        if not fields or fields == ["*PLOC"]:
            continue
        name, x, y, layer, net = fields
        if name in contacts:
            raise ValueError(f"Duplicate PLOC source {name}")
        contacts[name] = _Contact(_grid(float(x), dbu), _grid(float(y), dbu), layer, net)
    return contacts


def extract_rails(
    gds: Path, mapping: Path, ploc: Path, widths: dict[str, float]
) -> dict[str, list[float]]:
    import klayout.db as db

    if not isinstance(widths, dict) or not all(
        isinstance(width, (float, int))
        and not isinstance(width, bool)
        and math.isfinite(width)
        and width > 0
        for width in widths.values()
    ):
        raise ValueError("emir.io_rail_widths requires positive widths in microns keyed by net")
    layout = db.Layout()
    layout.read(str(gds))
    top = layout.top_cell()
    bounds = top.bbox()
    layers = {}
    boxes = {}
    missing = set(widths)
    contacts = _contacts(ploc, layout.dbu)
    for name, rail in contacts.items():
        if rail.net not in widths or not name.endswith(":rail"):
            continue
        if rail.layer not in layers:
            idx = layout.find_layer(*_drawing_layer(mapping, rail.layer))
            if idx is None:
                raise ValueError(f"Missing IO rail layer {rail.layer} in GDS")
            layers[rail.layer] = db.Region(top.begin_shapes_rec(idx)).merged()
        width = _grid(widths[rail.net], layout.dbu)
        core = contacts.get(name.removesuffix(":rail"))
        if core is not None:
            _verify_terminal(layout, mapping, core, rail, width)
        box = _rail_box(layers[rail.layer], bounds, rail.x, rail.y, width)
        boxes[name] = [
            round(n * layout.dbu, 12) for n in (box.left, box.bottom, box.right, box.top)
        ]
        missing.discard(rail.net)
    if missing:
        raise ValueError(f"Missing IO rail PLOC sources for {sorted(missing)}")
    return boxes


def io_rail_boxes(
    workspace: Workspace, step: EccStep, ploc: Path, widths: dict[str, float]
) -> dict[str, list[float]]:
    layout = step.input.def_
    mapping = workspace.pdk.mapping_file
    if not layout or not mapping:
        raise ValueError("IO rails require a Filler DEF and a PDK layer map")
    gds = layout.with_name(f"{workspace.design.name}_filler.gds")
    if verified_filler_merge(workspace, layout, gds) is None:
        raise ValueError(
            "IO rails require the verified merged Filler GDS matching the input DEF and PDK"
        )
    boxes = extract_rails(gds, Path(mapping), ploc, widths)
    workspace.logger.warning(
        "EMIR uses a reduced IO rail model from %s. Only straight GDS bands at PLOC sources "
        "are included. Corners, parallel rails and inter-layer paths are not extracted. "
        "Use for flow validation only. Rail boxes in microns: %s",
        gds,
        boxes,
    )
    return boxes
