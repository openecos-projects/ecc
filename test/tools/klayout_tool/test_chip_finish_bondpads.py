import klayout.db as db
import pytest

from chipcompiler.tools.klayout_tool.bondpads import (
    BondpadPlanError,
    BondpadTarget,
    pad_footprints,
    plan_bondpads,
)
from chipcompiler.tools.klayout_tool.chip_finish import is_io_ring_cell

_MET5 = (85, 1)
_T4M2 = (103, 1)


def _pad_library() -> db.Layout:
    """Pad cells shaped like the foundry ones: footprints are ``*_BASE`` children."""
    lib = db.Layout()
    lib.dbu = 0.001
    t4m2 = lib.layer(*_T4M2)
    met5 = lib.layer(*_MET5)
    bases = {}
    for name, width in (("PAD_P50_BASE", 45000), ("PAD_P55_BASE", 50000)):
        base = lib.create_cell(name)
        base.shapes(t4m2).insert(db.Box(1500, 1500, width - 1500, 66500))
        bases[name] = base.cell_index()
    for name, base, x, y in (
        ("PAD_P50_DUP_LINE_B", "PAD_P50_BASE", -7500, -400),
        ("PAD_P55_DUP_LINE_STAG_B", "PAD_P55_BASE", -10000, -400),
        ("PAD_P55_DUP_STAG_T", "PAD_P55_BASE", -10000, 73420),
    ):
        cell = lib.create_cell(name)
        cell.insert(db.CellInstArray(bases[base], db.Trans(x, y)))
        if name.endswith("_T"):
            cell.shapes(met5).insert(db.Box(-8500, 68600, 38500, 139900))
    for name, base, xs in (
        ("PAD_P50_OSC_DUP_LINE", "PAD_P50_BASE", (-17500, 32500)),
        ("PAD_P55_OSC_DUP_LINE", "PAD_P55_BASE", (-22500, 32500)),
    ):
        cell = lib.create_cell(name)
        for x in xs:
            cell.insert(db.CellInstArray(bases[base], db.Trans(x, -400)))
    return lib


def _ring(pitch_um: float, count: int) -> tuple[db.Layout, db.Cell, list[BondpadTarget]]:
    """*count* 30 um bondable IO cells on the bottom edge, *pitch_um* apart."""
    layout = db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("chip")
    io = layout.create_cell("Master_PDBSDU")
    io.shapes(layout.layer(84, 1)).insert(db.Box(0, 0, 30000, 119500))
    targets = []
    for i in range(count):
        trans = db.Trans(db.Trans.R0, 200000 + round(i * pitch_um * 1000), 0)
        top.insert(db.CellInstArray(io.cell_index(), trans))
        targets.append(BondpadTarget("Master_PDBSDU", "standard", db.ICplxTrans(trans)))
    return layout, top, targets


def _load(lib: db.Layout):
    def load(names: set[str]) -> db.Layout:
        assert all(lib.has_cell(name) for name in names)
        return lib

    return load


def _pad_boxes(lib: db.Layout, placements) -> list[db.Box]:
    return [trans * box for name, trans in placements for box in pad_footprints(lib, name)]


def test_spread_io_cells_get_single_row_pads():
    lib = _pad_library()
    layout, top, targets = _ring(50.0, 4)

    plan = plan_bondpads(layout, top, targets, _load(lib), is_io_ring_cell)

    assert plan.scheme == "single_row"
    assert [name for name, _ in plan.placements] == ["PAD_P50_DUP_LINE_B"] * 4


def test_abutting_io_cells_get_alternating_staggered_pads_that_keep_their_spacing():
    lib = _pad_library()
    layout, top, targets = _ring(30.0, 5)

    plan = plan_bondpads(layout, top, targets, _load(lib), is_io_ring_cell)

    assert plan.scheme == "staggered"
    assert [name for name, _ in plan.placements] == [
        "PAD_P55_DUP_LINE_STAG_B",
        "PAD_P55_DUP_STAG_T",
    ] * 2 + ["PAD_P55_DUP_LINE_STAG_B"]
    boxes = _pad_boxes(lib, plan.placements)
    for i, box in enumerate(boxes):
        for other in boxes[i + 1 :]:
            assert not box.enlarged(4999, 4999).overlaps(other)


def test_staggered_pads_refuse_core_metal_under_the_inner_row():
    lib = _pad_library()
    layout, top, targets = _ring(30.0, 3)
    core_wire = layout.create_cell("core_net_7")
    core_wire.shapes(layout.layer(*_MET5)).insert(db.Box(0, 0, 2000, 30000))
    top.insert(db.CellInstArray(core_wire.cell_index(), db.Trans(240000, 110000)))

    with pytest.raises(BondpadPlanError) as exc:
        plan_bondpads(layout, top, targets, _load(lib), is_io_ring_cell)

    message = str(exc.value)
    assert "single_row: the pad of Master_PDBSDU" in message
    assert "inner-row pads overlap or crowd core geometry" in message
    assert "85/1" in message


def test_io_cells_too_close_for_either_scheme_fail_with_both_reasons():
    lib = _pad_library()
    layout, top, targets = _ring(20.0, 3)

    with pytest.raises(BondpadPlanError) as exc:
        plan_bondpads(layout, top, targets, _load(lib), is_io_ring_cell)

    message = str(exc.value)
    assert "single_row:" in message
    assert "staggered: the pad of Master_PDBSDU at (240.00, 0.00) um" in message


def test_a_pad_cell_without_a_base_footprint_is_rejected():
    lib = db.Layout()
    lib.create_cell("PAD_P50_DUP_LINE_B")

    with pytest.raises(ValueError, match="no \\*_BASE pad footprint"):
        pad_footprints(lib, "PAD_P50_DUP_LINE_B")


def test_footprints_survive_klayout_copy_suffixes():
    lib = db.Layout()
    base = lib.create_cell("PAD_P50_BASE$1")
    base.shapes(lib.layer(*_T4M2)).insert(db.Box(0, 0, 45000, 68000))
    pad = lib.create_cell("PAD_P50_DUP_LINE_B")
    pad.insert(db.CellInstArray(base.cell_index(), db.Trans(-7500, -400)))

    assert pad_footprints(lib, "PAD_P50_DUP_LINE_B") == [db.Box(-7500, -400, 37500, 67600)]


def test_marker_layers_under_the_inner_row_do_not_block_staggered_pads():
    lib = _pad_library()
    t_cell = lib.cell("PAD_P55_DUP_STAG_T")
    t_cell.shapes(lib.layer(351, 12)).insert(db.Box(0, 0, 30000, 119500))
    layout, top, targets = _ring(30.0, 3)
    marker = layout.create_cell("PINS")
    marker.shapes(layout.layer(351, 12)).insert(db.Box(0, 0, 400000, 400000))
    top.insert(db.CellInstArray(marker.cell_index(), db.Trans(0, 0)))

    plan = plan_bondpads(layout, top, targets, _load(lib), is_io_ring_cell)

    assert plan.scheme == "staggered"


def test_core_metal_within_spacing_of_an_inner_pad_blocks_staggered_pads():
    lib = _pad_library()
    layout, top, targets = _ring(30.0, 3)
    # The middle inner pad's MET5 spans x 221.5..268.5 um; this wire ends 0.3 um short of it.
    near = layout.create_cell("core_net_9")
    near.shapes(layout.layer(*_MET5)).insert(db.Box(0, 0, 2000, 20000))
    top.insert(db.CellInstArray(near.cell_index(), db.Trans(219200, 100000)))

    with pytest.raises(BondpadPlanError, match="on 85/1"):
        plan_bondpads(layout, top, targets, _load(lib), is_io_ring_cell)
