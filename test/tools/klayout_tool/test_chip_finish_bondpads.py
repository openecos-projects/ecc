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
_ALPAD = (122, 1)


def _pad_library() -> db.Layout:
    """Pad cells shaped like the foundry ones: footprints are ``*_BASE`` children with ALPAD."""
    lib = db.Layout()
    lib.dbu = 0.001
    t4m2 = lib.layer(*_T4M2)
    met5 = lib.layer(*_MET5)
    alpad = lib.layer(*_ALPAD)
    bases = {}
    for name, width in (("PAD_P50_BASE", 45000), ("PAD_P55_BASE", 50000)):
        base = lib.create_cell(name)
        base.shapes(t4m2).insert(db.Box(1500, 1500, width - 1500, 66500))
        base.shapes(alpad).insert(db.Box(0, 0, width, 68000))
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


def test_verify_native_bondpads_accepts_merged_and_rejects_abstract_or_partial(tmp_path):
    import json

    from chipcompiler.data import Workspace
    from chipcompiler.tools.klayout_tool.chip_finish import (
        _is_bondpad_cell,
        _native_bondpad_settings,
        _trans_key,
        _verify_native_bondpads,
    )

    lib = _pad_library()
    layout, top, targets = _ring(50.0, 3)

    # Without native flag and without native bondpads -> None (legacy KLayout path).
    assert _verify_native_bondpads(layout, top, targets, native_enabled=False) is None

    # Native flag enabled but 0 bondpads in GDS -> fail closed.
    with pytest.raises(ValueError, match="0 bondpad instances"):
        _verify_native_bondpads(layout, top, targets, native_enabled=True)

    # Copy merged PAD_P50_DUP_LINE_B into Master_PAD_P50_DUP_LINE_B and place on all 3 targets.
    pad_master = layout.create_cell("Master_PAD_P50_DUP_LINE_B")
    pad_master.copy_tree(lib.cell("PAD_P50_DUP_LINE_B"))
    for target in targets:
        top.insert(db.CellInstArray(pad_master.cell_index(), target.trans))

    # Routed net cell named PAD_CLK must NOT be misclassified as a bondpad overlay.
    pad_clk = layout.create_cell("PAD_CLK")
    pad_clk.shapes(layout.layer(*_MET5)).insert(db.Box(0, 0, 1000, 1000))
    top.insert(db.CellInstArray(pad_clk.cell_index(), db.Trans(50000, 50000)))
    assert not _is_bondpad_cell("PAD_CLK")

    verified = _verify_native_bondpads(layout, top, targets, native_enabled=True)
    assert verified is not None
    scheme, counts = verified
    assert scheme == "single_row"
    assert dict(counts) == {"PAD_P50_DUP_LINE_B": 3}

    # Unmerged abstract bondpad (no *_BASE subcell) must fail closed.
    layout_abs, top_abs, targets_abs = _ring(50.0, 2)
    abs_pad = layout_abs.create_cell("Master_PAD_P50_DUP_LINE_B")
    abs_pad.shapes(layout_abs.layer(84, 1)).insert(db.Box(0, 0, 30000, 119500))
    for target in targets_abs:
        top_abs.insert(db.CellInstArray(abs_pad.cell_index(), target.trans))
    with pytest.raises(ValueError, match="no \\*_BASE pad footprint"):
        _verify_native_bondpads(layout_abs, top_abs, targets_abs, native_enabled=True)

    # Missing ALPAD 122/1 bond metal inside *_BASE must fail closed.
    layout_no_alpad, top_no_alpad, targets_no_alpad = _ring(50.0, 2)
    bp_no_alpad = layout_no_alpad.create_cell("Master_PAD_P50_DUP_LINE_B")
    bp_no_alpad.copy_tree(lib.cell("PAD_P50_DUP_LINE_B"))
    alpad_idx = layout_no_alpad.find_layer(*_ALPAD)
    assert alpad_idx is not None
    for cell in layout_no_alpad.each_cell():
        cell.shapes(alpad_idx).clear()
    for target in targets_no_alpad:
        top_no_alpad.insert(db.CellInstArray(bp_no_alpad.cell_index(), target.trans))
    with pytest.raises(ValueError, match="ALPAD 122/1"):
        _verify_native_bondpads(
            layout_no_alpad, top_no_alpad, targets_no_alpad, native_enabled=True
        )

    # Exact DEF host identity exclusions: valid passes, bonded excluded/typo fail, all passes.
    layout_ex, top_ex, targets_ex = _ring(50.0, 2)
    bp_ex = layout_ex.create_cell("Master_PAD_P50_DUP_LINE_B")
    bp_ex.copy_tree(lib.cell("PAD_P50_DUP_LINE_B"))
    def_host_names = {
        _trans_key(targets_ex[0].trans): "u_sig_0",
        _trans_key(targets_ex[1].trans): "u_sig_1",
    }
    top_ex.insert(db.CellInstArray(bp_ex.cell_index(), targets_ex[0].trans))
    ok_ex = _verify_native_bondpads(
        layout_ex,
        top_ex,
        targets_ex,
        native_enabled=True,
        excluded_names={"u_sig_1"},
        def_host_names=def_host_names,
    )
    assert ok_ex == ("single_row", {"PAD_P50_DUP_LINE_B": 1})
    with pytest.raises(ValueError, match="unknown or non-bondable"):
        _verify_native_bondpads(
            layout_ex,
            top_ex,
            targets_ex,
            native_enabled=True,
            excluded_names={"u_typo"},
            def_host_names=def_host_names,
        )
    with pytest.raises(ValueError, match="excluded IO host 'u_sig_0' must not have"):
        _verify_native_bondpads(
            layout_ex,
            top_ex,
            targets_ex,
            native_enabled=True,
            excluded_names={"u_sig_0"},
            def_host_names=def_host_names,
        )
    layout_empty, top_empty, targets_empty = _ring(50.0, 2)
    empty_res = _verify_native_bondpads(
        layout_empty,
        top_empty,
        targets_empty,
        native_enabled=True,
        excluded_names={"u_sig_0", "u_sig_1"},
        def_host_names={
            _trans_key(targets_empty[0].trans): "u_sig_0",
            _trans_key(targets_empty[1].trans): "u_sig_1",
        },
    )
    assert empty_res == (None, {})

    # Wrong pad variant for host kind (P50 on OSC) and mixed P50+P55 schemes fail closed.
    layout_osc, top_osc, _ = _ring(50.0, 0)
    osc_cell = layout_osc.create_cell("Master_POSCX")
    osc_cell.shapes(layout_osc.layer(84, 1)).insert(db.Box(0, 0, 60000, 119500))
    osc_trans = db.ICplxTrans(db.Trans(200000, 0))
    top_osc.insert(db.CellInstArray(osc_cell.cell_index(), osc_trans))
    bad_p50 = layout_osc.create_cell("Master_PAD_P50_DUP_LINE_B")
    bad_p50.copy_tree(lib.cell("PAD_P50_DUP_LINE_B"))
    top_osc.insert(db.CellInstArray(bad_p50.cell_index(), osc_trans))
    with pytest.raises(ValueError, match="not an allowed variant"):
        _verify_native_bondpads(
            layout_osc,
            top_osc,
            [BondpadTarget("Master_POSCX", "osc", osc_trans)],
            native_enabled=True,
        )

    layout_mix, top_mix, targets_mix = _ring(60.0, 2)
    p50_m = layout_mix.create_cell("Master_PAD_P50_DUP_LINE_B")
    p50_m.copy_tree(lib.cell("PAD_P50_DUP_LINE_B"))
    p55_m = layout_mix.create_cell("Master_PAD_P55_DUP_LINE_STAG_B")
    p55_m.copy_tree(lib.cell("PAD_P55_DUP_LINE_STAG_B"))
    top_mix.insert(db.CellInstArray(p50_m.cell_index(), targets_mix[0].trans))
    top_mix.insert(db.CellInstArray(p55_m.cell_index(), targets_mix[1].trans))
    with pytest.raises(ValueError, match="incompatible bondpad schemes"):
        _verify_native_bondpads(layout_mix, top_mix, targets_mix, native_enabled=True)

    # 2-element bondpad array spaced 10 um apart is expanded and rejected.
    layout_arr, top_arr, targets_arr = _ring(50.0, 1)
    arr_bp = layout_arr.create_cell("Master_PAD_P50_DUP_LINE_B")
    arr_bp.copy_tree(lib.cell("PAD_P50_DUP_LINE_B"))
    top_arr.insert(
        db.CellInstArray(
            arr_bp.cell_index(),
            db.Trans(200000, 0),
            db.Vector(10000, 0),
            db.Vector(0, 0),
            2,
            1,
        )
    )
    with pytest.raises(ValueError, match="does not match any bondable IO cell"):
        _verify_native_bondpads(layout_arr, top_arr, targets_arr, native_enabled=True)

    # Non-unit mag, non-orthogonal rotation, and duplicate host keys must fail closed.
    no_mirror = False
    with pytest.raises(ValueError, match="non-unit magnification"):
        _trans_key(db.ICplxTrans(0.5, 0.0, no_mirror, db.Vector(0, 0)))
    with pytest.raises(ValueError, match="non-orthogonal rotation"):
        _trans_key(db.ICplxTrans(1.0, 0.4, no_mirror, db.Vector(0, 0)))
    with pytest.raises(ValueError, match="duplicate IO host transform"):
        _verify_native_bondpads(layout, top, [targets[0], targets[0]], native_enabled=True)

    # Overlapping final-GDS MET5 beneath native inner-row PAD_P55_DUP_STAG_T must fail closed.
    layout_m5, top_m5, targets_m5 = _ring(30.0, 3)
    stag_b = layout_m5.create_cell("Master_PAD_P55_DUP_LINE_STAG_B")
    stag_b.copy_tree(lib.cell("PAD_P55_DUP_LINE_STAG_B"))
    stag_t = layout_m5.create_cell("Master_PAD_P55_DUP_STAG_T")
    stag_t.copy_tree(lib.cell("PAD_P55_DUP_STAG_T"))
    top_m5.insert(db.CellInstArray(stag_b.cell_index(), targets_m5[0].trans))
    top_m5.insert(db.CellInstArray(stag_t.cell_index(), targets_m5[1].trans))
    top_m5.insert(db.CellInstArray(stag_b.cell_index(), targets_m5[2].trans))
    assert _verify_native_bondpads(layout_m5, top_m5, targets_m5, native_enabled=True) == (
        "staggered",
        {"PAD_P55_DUP_LINE_STAG_B": 2, "PAD_P55_DUP_STAG_T": 1},
    )
    top_m5.shapes(layout_m5.layer(*_MET5)).insert(db.Box(235000, 110000, 245000, 130000))
    with pytest.raises(ValueError, match="overlap or crowd final core routing geometry"):
        _verify_native_bondpads(layout_m5, top_m5, targets_m5, native_enabled=True)

    # Strict settings reader: mode != io_cell disables bonding; corrupt JSON raises ValueError.
    cfg_dir = tmp_path / "ws" / "config"
    cfg_dir.mkdir(parents=True)
    fp_file = cfg_dir / "floorplan_ecc.json"
    ws = Workspace(directory=tmp_path / "ws")
    fp_file.write_text(
        json.dumps(
            {
                "io_placer": {
                    "mode": "auto",
                    "io_cell": {"bond_pad": {"enable": True, "exclude_instances": ["u0"]}},
                }
            }
        ),
        encoding="utf-8",
    )
    assert _native_bondpad_settings(ws) == (False, set())
    fp_file.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError, match="Unreadable floorplan config"):
        _native_bondpad_settings(ws)


@pytest.mark.parametrize(
    "orient",
    [
        db.Trans.R0,
        db.Trans.R90,
        db.Trans.R180,
        db.Trans.R270,
        db.Trans.M0,
        db.Trans.M45,
        db.Trans.M90,
        db.Trans.M135,
    ],
)
def test_verify_native_bondpads_accepts_all_eight_orthogonal_orientations(orient):
    from chipcompiler.tools.klayout_tool.chip_finish import _verify_native_bondpads

    lib = _pad_library()
    layout = db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("chip")
    io = layout.create_cell("Master_PDBSDU")
    io.shapes(layout.layer(84, 1)).insert(db.Box(0, 0, 30000, 119500))
    bp = layout.create_cell("Master_PAD_P50_DUP_LINE_B")
    bp.copy_tree(lib.cell("PAD_P50_DUP_LINE_B"))
    trans = db.ICplxTrans(db.Trans(orient, 200000, 200000))
    top.insert(db.CellInstArray(io.cell_index(), trans))
    top.insert(db.CellInstArray(bp.cell_index(), trans))
    res = _verify_native_bondpads(
        layout,
        top,
        [BondpadTarget("Master_PDBSDU", "standard", trans)],
        native_enabled=True,
    )
    assert res == ("single_row", {"PAD_P50_DUP_LINE_B": 1})
