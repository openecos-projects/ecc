"""Choose and place ICS55 bondpad overlays for an IO pad ring.

The foundry pad library offers two schemes:

- ``single_row``: ``PAD_P50_DUP_LINE_B`` puts a 45 um pad in the outer row of each
  bondable IO cell. Pads sit on a 50 um pitch, so the IO cells must be spread.
- ``staggered``: ``PAD_P55_DUP_LINE_STAG_B`` (outer row) and ``PAD_P55_DUP_STAG_T``
  (inner row) carry 50 um pads on a 55 um pitch per row, so IO cells can abut at
  30 um when neighbours alternate rows. The inner-row pad covers the inner part of
  the IO cell and reaches past it toward the core, so no core geometry may sit there.

A pad's footprint is the union of its ``PAD_*_BASE`` children (``PAD_*_BASE$N`` once
copied into a layout that already holds one). Pads must keep
``PAD_SPACING_UM`` between footprints: the gap that both pitches leave between pads.
The plan tries ``single_row`` first, then ``staggered``, and raises
``BondpadPlanError`` with the reason when neither fits. It never returns pads that
overlap each other or the core.
"""

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

import klayout.db as db

PadKind = Literal["standard", "osc"]
Scheme = Literal["single_row", "staggered"]

#: 50 um pitch minus 45 um pads (P50), and 55 um pitch minus 50 um pads (P55).
PAD_SPACING_UM = 5.0

SCHEME_CELLS: dict[Scheme, dict[str, tuple[str, ...]]] = {
    "single_row": {
        "standard": ("PAD_P50_DUP_LINE_B",),
        "osc": ("PAD_P50_OSC_DUP_LINE",),
    },
    "staggered": {
        "standard": ("PAD_P55_DUP_LINE_STAG_B", "PAD_P55_DUP_STAG_T"),
        "osc": ("PAD_P55_OSC_DUP_LINE",),
    },
}
INNER_ROW_CELLS: frozenset[str] = frozenset({"PAD_P55_DUP_STAG_T"})
#: Conductors an inner-row pad draws on, with the spacing core geometry must keep
#: from them (ics55.drc: MET4/MET5 wide-metal S.3, T4M2.S.1, T4V2.S.1, V4.S.1).
#: Marker layers such as the CHIPBLK boundary (351/12) cover every IO cell and are
#: not checked.
INNER_ROW_CLEARANCE_UM: dict[tuple[int, int], float] = {
    (84, 1): 0.50,
    (85, 1): 0.50,
    (94, 1): 0.11,
    (103, 1): 0.40,
    (113, 1): 0.34,
}
_FOOTPRINT_SUFFIX = "_BASE"
#: KLayout names a copied cell ``NAME$1`` when ``NAME`` already exists.
_FOOTPRINT_RE = re.compile(r"_BASE(\$\d+)?$")


class BondpadPlanError(ValueError):
    """No bondpad scheme fits the IO ring."""


@dataclass(frozen=True)
class BondpadTarget:
    io_cell: str
    kind: str
    trans: db.ICplxTrans


@dataclass(frozen=True)
class BondpadPlan:
    scheme: Scheme
    placements: tuple[tuple[str, db.ICplxTrans], ...]


def scheme_cell_names(scheme: Scheme) -> set[str]:
    return {name for names in SCHEME_CELLS[scheme].values() for name in names}


def pad_footprints(library: db.Layout, cell_name: str) -> list[db.Box]:
    """The ``PAD_*_BASE`` boxes of *cell_name* in its own coordinates (dbu)."""
    cell = library.cell(cell_name)
    boxes = [
        inst.bbox()
        for inst in cell.each_inst()
        if _FOOTPRINT_RE.search(library.cell_name(inst.cell_index))
    ]
    if not boxes:
        raise ValueError(f"bondpad cell {cell_name} has no *{_FOOTPRINT_SUFFIX} pad footprint")
    return boxes


def _ring_order(target: BondpadTarget) -> tuple[int, int]:
    """Group targets by ring side (IO cell rotation), then by position along it."""
    side = round(target.trans.angle) % 360
    disp = target.trans.disp
    return (side, disp.x if side in (0, 180) else disp.y)


def _location(layout: db.Layout, target: BondpadTarget) -> str:
    disp = target.trans.disp
    return f"{target.io_cell} at ({disp.x * layout.dbu:.2f}, {disp.y * layout.dbu:.2f}) um"


def _assign(
    layout: db.Layout,
    library: db.Layout,
    targets: Sequence[BondpadTarget],
    scheme: Scheme,
) -> tuple[list[tuple[str, BondpadTarget]], str | None]:
    """Give each target the first variant whose pads keep their spacing; else report."""
    spacing = round(PAD_SPACING_UM / layout.dbu)
    placed: list[tuple[db.Box, BondpadTarget]] = []
    chosen: list[tuple[str, BondpadTarget]] = []
    for target in targets:
        clash: BondpadTarget | None = None
        for variant in SCHEME_CELLS[scheme].get(target.kind, ()):
            boxes = [target.trans * box for box in pad_footprints(library, variant)]
            clash = next(
                (
                    other
                    for box in boxes
                    for other_box, other in placed
                    if box.enlarged(spacing, spacing).overlaps(other_box)
                ),
                None,
            )
            if clash is None:
                placed.extend((box, target) for box in boxes)
                chosen.append((variant, target))
                break
        if clash is not None:
            return chosen, (
                f"the pad of {_location(layout, target)} comes within {PAD_SPACING_UM:g} um "
                f"of the pad of {_location(layout, clash)}"
            )
    return chosen, None


def _core_geometry(
    layout: db.Layout,
    top_cell: db.Cell,
    layer: int,
    window: db.Box,
    is_io_ring_cell: Callable[[str], bool],
) -> db.Region:
    """Design geometry on *layer* inside *window*, leaving out IO ring cells."""
    region = db.Region(top_cell.shapes(layer)) & db.Region(window)
    for inst in top_cell.each_inst():
        if not inst.bbox().overlaps(window) or is_io_ring_cell(layout.cell_name(inst.cell_index)):
            continue
        child = db.Region(layout.cell(inst.cell_index).begin_shapes_rec(layer))
        region += child.transformed(inst.cplx_trans) & db.Region(window)
    return region


def _inner_row_conflicts(
    layout: db.Layout,
    library: db.Layout,
    top_cell: db.Cell,
    chosen: Iterable[tuple[str, BondpadTarget]],
    is_io_ring_cell: Callable[[str], bool],
) -> list[str]:
    """Report inner-row pads whose conductors touch or crowd core geometry on a layer."""
    conflicts: list[str] = []
    for variant, target in chosen:
        if variant.removeprefix("Master_") not in INNER_ROW_CELLS:
            continue
        pad_cell = library.cell(variant)
        for lib_layer in library.layer_indexes():
            pad = db.Region(pad_cell.begin_shapes_rec(lib_layer)).transformed(target.trans)
            if pad.is_empty():
                continue
            info = library.get_info(lib_layer)
            clearance_um = INNER_ROW_CLEARANCE_UM.get((info.layer, info.datatype))
            if clearance_um is None:
                continue
            design_layer = layout.find_layer(info.layer, info.datatype)
            if design_layer is None:
                continue
            keep_out = pad.sized(round(clearance_um / layout.dbu))
            core = _core_geometry(layout, top_cell, design_layer, keep_out.bbox(), is_io_ring_cell)
            if not (keep_out & core).is_empty():
                conflicts.append(f"{_location(layout, target)} on {info.layer}/{info.datatype}")
                break
    return conflicts


def plan_bondpads(
    layout: db.Layout,
    top_cell: db.Cell,
    targets: Sequence[BondpadTarget],
    load_library: Callable[[set[str]], db.Layout],
    is_io_ring_cell: Callable[[str], bool],
) -> BondpadPlan:
    """Pick the first scheme whose pads keep their spacing and clear the core."""
    ordered = sorted(targets, key=_ring_order)
    reasons: list[str] = []
    for scheme in ("single_row", "staggered"):
        library = load_library(scheme_cell_names(scheme))
        chosen, clash = _assign(layout, library, ordered, scheme)
        if clash is not None:
            reasons.append(f"{scheme}: {clash}")
            continue
        if scheme == "staggered":
            conflicts = _inner_row_conflicts(layout, library, top_cell, chosen, is_io_ring_cell)
            if conflicts:
                shown = "; ".join(conflicts[:3])
                more = f" and {len(conflicts) - 3} more" if len(conflicts) > 3 else ""
                reasons.append(
                    f"staggered: inner-row pads overlap or crowd core geometry ({shown}{more})"
                )
                continue
        return BondpadPlan(scheme, tuple((variant, t.trans) for variant, t in chosen))
    raise BondpadPlanError(
        "no bondpad scheme fits this IO ring. "
        + " | ".join(reasons)
        + ". Spread the bondable IO cells to a 50 um pitch, or keep MET4/MET5/T4M2 "
        "out of the inner-row pad area so staggered pads fit."
    )
