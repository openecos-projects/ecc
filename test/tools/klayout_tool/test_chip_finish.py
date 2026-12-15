"""Unit and live KLayout integration tests for post-harden chip finishing."""

import gzip
import json
from pathlib import Path

import klayout.db as db
import pytest

from chipcompiler.data import (
    CheckState,
    OriginDesign,
    SkippableStepEnum,
    ToolName,
    Workspace,
)
from chipcompiler.data.pdk import PDK
from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items
from chipcompiler.tools.klayout_tool import (
    build_step,
    build_step_space,
    parse_lyrdb,
    resolve_klayout_bin_or_none,
    run_klayout_batch,
    run_step,
)
from chipcompiler.tools.klayout_tool.chip_finish import (
    OSC_BONDPAD_CELL,
    STANDARD_BONDPAD_CELL,
    classify_io_bondpad,
    is_io_ring_cell,
    parse_def_diearea_um,
)

_PR_PDK_ROOT = Path("/home/hp013579/ecos-work/prs_signoff/PR-PDK-1")
_PDK_IO_GDS = _PR_PDK_ROOT / "IP" / "IO" / "gds" / "IC055L_GPIO3P3V_CDG_6M_0901.gds"
_PDK_BONDPAD_GDS = _PR_PDK_ROOT / "IP" / "IO" / "gds" / "IC055L_PAD_1P6M_5IM_T4M2.gds"
_PDK_SEALRING_SCRIPT = _PR_PDK_ROOT / "pv" / "klayout" / "scripts" / "sealring.py"
_PDK_DRC_DECK = _PR_PDK_ROOT / "pv" / "klayout" / "drc" / "ics55.drc"


def _write_def(path: Path, width_um: float, height_um: float, *, units: int = 1000) -> Path:
    text = (
        "VERSION 5.8 ;\n"
        "DESIGN top_chip ;\n"
        f"UNITS DISTANCE MICRONS {units} ;\n"
        f"DIEAREA ( 0 0 ) ( {round(width_um * units)} {round(height_um * units)} ) ;\n"
        "END DESIGN\n"
    )
    if path.suffix == ".gz":
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            handle.write(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _make_chip_finish_workspace(
    tmp_path: Path,
    *,
    design_name: str = "top_chip",
    input_gds: Path | None,
    input_def: Path | None = None,
    pdk: PDK | None = None,
    parameters: dict | None = None,
):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name=design_name),
        pdk=pdk if pdk is not None else PDK(name="ics55-empty"),
    )
    if parameters:
        workspace.parameters.data.update(parameters)
    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.CHIP_FINISH.value,
        input_def=input_def,
        input_verilog=None,
        input_gds=input_gds,
    )
    build_step_space(step)
    return workspace, step


def _write_synthetic_bondpad_gds(path: Path) -> Path:
    layout = db.Layout()
    layout.dbu = 0.001
    m4 = layout.layer(84, 1)
    pa = layout.layer(124, 1)

    std_pad = layout.create_cell(STANDARD_BONDPAD_CELL)
    std_pad.shapes(m4).insert(db.Box(4500, 68600, 25500, 72415))
    std_pad.shapes(pa).insert(db.Box(-6000, 1100, 36000, 66100))

    osc_pad = layout.create_cell(OSC_BONDPAD_CELL)
    osc_pad.shapes(m4).insert(db.Box(4500, 68600, 55500, 72415))
    osc_pad.shapes(pa).insert(db.Box(-16000, 1100, 26000, 66100))
    osc_pad.shapes(pa).insert(db.Box(34000, 1100, 76000, 66100))

    layout.write(str(path))
    return path


def _write_mock_sealring_script(path: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                "import argparse",
                "import klayout.db as db",
                "p = argparse.ArgumentParser()",
                "p.add_argument('--input', required=True)",
                "p.add_argument('--output', required=True)",
                "p.add_argument('--die-width', type=float, required=True)",
                "p.add_argument('--die-height', type=float, required=True)",
                "p.add_argument('--top-cell', default=None)",
                "a = p.parse_args()",
                "ly = db.Layout()",
                "ly.read(a.input)",
                "top = ly.cell(a.top_cell) if a.top_cell else ly.top_cell()",
                "sr = ly.create_cell('ics55_sealring')",
                "w = round(a.die_width / ly.dbu)",
                "h = round(a.die_height / ly.dbu)",
                "outer = db.Region(db.Box(0, 0, w, h))",
                "inner = db.Region(db.Box(24000, 24000, w - 24000, h - 24000))",
                "ring = outer - inner",
                "sr.shapes(ly.layer(354, 13)).insert(ring)",
                "top.insert(db.CellInstArray(sr.cell_index(), db.Trans(0, 0)))",
                "ly.write(a.output)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def test_classify_io_bondpad_and_io_ring_detection():
    for name in (
        "PDBSDU",
        "Master_PDBSDU",
        "PDISDU",
        "PANA2",
        "PANA2C",
        "PVDD1",
        "PVDD2",
        "PVDDPOC",
        "PVDDANA1",
        "PVSS1",
        "PVSS2",
        "PVSSANA1",
    ):
        assert classify_io_bondpad(name) == STANDARD_BONDPAD_CELL
        assert is_io_ring_cell(name) is True

    for name in ("POSCX", "POSCXFR", "POSCX1", "Master_POSCX1", "POSCX3"):
        assert classify_io_bondpad(name) == OSC_BONDPAD_CELL
        assert is_io_ring_cell(name) is True

    for name in ("PCORNER", "Master_PCORNER", "PFILL01", "PFILL10", "Master_PFILL10", "PCUT"):
        assert classify_io_bondpad(name) is None
        assert is_io_ring_cell(name) is True

    for name in ("INVX1_9TSVT", "Master_INVX1_9TSVT", "FILL1_9TSVT", STANDARD_BONDPAD_CELL):
        assert classify_io_bondpad(name) is None
        assert is_io_ring_cell(name) is False


def test_parse_def_diearea_um_plain_and_gzipped(tmp_path):
    plain = _write_def(tmp_path / "design.def", 320.5, 240.0, units=1000)
    gzipped = _write_def(tmp_path / "design.def.gz", 500.0, 600.0, units=2000)

    assert parse_def_diearea_um(plain) == pytest.approx((320.5, 240.0))
    assert parse_def_diearea_um(gzipped) == pytest.approx((500.0, 600.0))
    assert parse_def_diearea_um(tmp_path / "missing.def") is None


def test_core_passthrough_mode_copies_gds_without_shift(tmp_path):
    input_gds = tmp_path / "core_in.gds"
    layout = db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("core_block")
    inv = layout.create_cell("Master_INVX1_9TSVT")
    inv.shapes(layout.layer(81, 1)).insert(db.Box(0, 0, 1000, 2000))
    top.insert(db.CellInstArray(inv.cell_index(), db.Trans(5000, 6000)))
    layout.write(str(input_gds))

    input_def = _write_def(tmp_path / "core.def", 100.0, 80.0)
    workspace, step = _make_chip_finish_workspace(
        tmp_path / "ws",
        design_name="core_block",
        input_gds=input_gds,
        input_def=input_def,
        pdk=None,
    )

    assert run_step(workspace, step) is True
    assert step.output.gds is not None and Path(step.output.gds).is_file()
    assert Path(step.output.gds).read_bytes() == input_gds.read_bytes()

    assert step.feature.step is not None
    payload = json.loads(Path(step.feature.step).read_text(encoding="utf-8"))
    assert payload["mode"] == "core_passthrough"
    assert payload["step"] == SkippableStepEnum.CHIP_FINISH.value
    assert payload["tool"] == ToolName.KLAYOUT.value
    assert payload["bondpads_placed"] == 0
    assert payload["sealring_generated"] is False
    assert payload["origin_shift_um"] == [0.0, 0.0]
    assert payload["inner_die_um"] == [100.0, 80.0]
    assert payload["outer_die_um"] == [100.0, 80.0]

    items = post_harden_step_checklist_items(workspace, step)
    assert len(items) == 1
    assert items[0]["id"] == "artifact.chip_finish.gds"
    assert items[0]["state"] == CheckState.PASS.value


def test_io_chip_bondpad_overlay_all_four_edges_rotations(tmp_path):
    input_gds = tmp_path / "io_chip_in.gds"
    layout = db.Layout()
    layout.dbu = 0.001
    m4 = layout.layer(84, 1)
    top = layout.create_cell("io_chip")

    for name, w_dbu in (
        ("Master_PDBSDU", 30000),
        ("Master_PANA2", 30000),
        ("Master_PVDD1", 30000),
        ("Master_POSCX1", 60000),
        ("Master_PCORNER", 119500),
        ("Master_PFILL10", 10000),
    ):
        cell = layout.create_cell(name)
        cell.shapes(m4).insert(db.Box(0, 0, w_dbu, 119500))

    placements = [
        ("Master_PCORNER", db.Trans(db.Trans.R0, 0, 0)),
        ("Master_PDBSDU", db.Trans(db.Trans.R0, 150000, 0)),
        ("Master_PFILL10", db.Trans(db.Trans.R0, 180000, 0)),
        ("Master_PANA2", db.Trans(db.Trans.R90, 400000, 150000)),
        ("Master_POSCX1", db.Trans(db.Trans.R180, 260000, 400000)),
        ("Master_PVDD1", db.Trans(db.Trans.R270, 0, 250000)),
    ]
    for name, trans in placements:
        top.insert(db.CellInstArray(layout.cell(name).cell_index(), trans))
    layout.write(str(input_gds))

    bondpad_gds = _write_synthetic_bondpad_gds(tmp_path / "bondpad.gds")
    sealring_script = _write_mock_sealring_script(tmp_path / "sealring.py")
    input_def = _write_def(tmp_path / "io_chip.def", 400.0, 400.0)
    pdk = PDK(
        name="ics55-test",
        bondpad_gds=bondpad_gds,
        klayout_sealring_script=sealring_script,
    )
    workspace, step = _make_chip_finish_workspace(
        tmp_path / "ws",
        design_name="io_chip",
        input_gds=input_gds,
        input_def=input_def,
        pdk=pdk,
    )

    assert run_step(workspace, step) is True
    assert step.feature.step is not None
    payload = json.loads(Path(step.feature.step).read_text(encoding="utf-8"))
    assert payload["mode"] == "io_chip"
    assert payload["bondpads_placed"] == 4
    assert payload["bondpads_by_type"] == {
        STANDARD_BONDPAD_CELL: 3,
        OSC_BONDPAD_CELL: 1,
    }
    assert payload["sealring_generated"] is True
    assert payload["origin_shift_um"] == [30.0, 30.0]
    assert payload["inner_die_um"] == [400.0, 400.0]
    assert payload["outer_die_um"] == [460.0, 460.0]

    out_layout = db.Layout()
    out_layout.read(str(step.output.gds))
    out_top = out_layout.cell("io_chip")

    io_trans_by_name: dict[str, db.ICplxTrans] = {}
    pad_trans: list[tuple[str, db.ICplxTrans]] = []
    for inst in out_top.each_inst():
        cname = out_layout.cell_name(inst.cell_index)
        if cname.startswith("Master_"):
            io_trans_by_name[cname] = inst.cplx_trans
        elif cname in (STANDARD_BONDPAD_CELL, OSC_BONDPAD_CELL):
            pad_trans.append((cname, inst.cplx_trans))

    assert len(pad_trans) == 4
    for expected_io, expected_pad in (
        ("Master_PDBSDU", STANDARD_BONDPAD_CELL),
        ("Master_PANA2", STANDARD_BONDPAD_CELL),
        ("Master_PVDD1", STANDARD_BONDPAD_CELL),
        ("Master_POSCX1", OSC_BONDPAD_CELL),
    ):
        assert (expected_pad, io_trans_by_name[expected_io]) in pad_trans

    # Verify +30.0 um shift on Master_PCORNER (originally at 0, 0).
    assert io_trans_by_name["Master_PCORNER"].disp == db.Vector(30000, 30000)


def test_io_chip_fails_closed_when_bondpad_gds_or_sealring_missing(tmp_path):
    input_gds = tmp_path / "io_chip.gds"
    layout = db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("io_chip")
    io_cell = layout.create_cell("Master_PDBSDU")
    io_cell.shapes(layout.layer(84, 1)).insert(db.Box(0, 0, 30000, 119500))
    top.insert(db.CellInstArray(io_cell.cell_index(), db.Trans(0, 0)))
    layout.write(str(input_gds))
    input_def = _write_def(tmp_path / "io_chip.def", 400.0, 400.0)

    # 1. Missing sealring script -> fail closed.
    bondpad_gds = _write_synthetic_bondpad_gds(tmp_path / "bondpad.gds")
    ws_no_sr, step_no_sr = _make_chip_finish_workspace(
        tmp_path / "ws_no_sr",
        design_name="io_chip",
        input_gds=input_gds,
        input_def=input_def,
        pdk=PDK(name="ics55-test", bondpad_gds=bondpad_gds, klayout_sealring_script=None),
    )
    assert run_step(ws_no_sr, step_no_sr) is False

    # 2. Missing bondpad GDS -> fail closed.
    sealring_script = _write_mock_sealring_script(tmp_path / "sealring.py")
    ws_no_pad, step_no_pad = _make_chip_finish_workspace(
        tmp_path / "ws_no_pad",
        design_name="io_chip",
        input_gds=input_gds,
        input_def=input_def,
        pdk=PDK(name="ics55-test", bondpad_gds=None, klayout_sealring_script=sealring_script),
    )
    assert run_step(ws_no_pad, step_no_pad) is False

    # 3. Missing input GDS -> fail closed.
    ws_no_in, step_no_in = _make_chip_finish_workspace(
        tmp_path / "ws_no_in",
        design_name="io_chip",
        input_gds=tmp_path / "does_not_exist.gds",
        input_def=input_def,
        pdk=PDK(
            name="ics55-test",
            bondpad_gds=bondpad_gds,
            klayout_sealring_script=sealring_script,
        ),
    )
    assert run_step(ws_no_in, step_no_in) is False


@pytest.mark.skipif(
    not (_PDK_IO_GDS.is_file() and _PDK_BONDPAD_GDS.is_file() and _PDK_SEALRING_SCRIPT.is_file()),
    reason="PR-PDK-1 IO/bondpad GDS or sealring.py not available on host",
)
def test_live_chip_finish_io_pad_ring_with_pdk_and_drc(tmp_path):
    # Build a real 400 x 400 um IO pad-ring GDS from PR-PDK-1's GPIO GDS.
    io_lib = db.Layout()
    io_lib.read(str(_PDK_IO_GDS))

    design_gds = tmp_path / "mini_chip_harden.gds"
    layout = db.Layout()
    layout.dbu = io_lib.dbu
    top = layout.create_cell("mini_chip")

    for src_name in ("PCORNER", "PDBSDU", "PVDD1", "PVSS1", "POSCX", "PFILL10"):
        master = layout.create_cell(f"Master_{src_name}")
        master.copy_tree(io_lib.cell(src_name))

    # Place 4 corners + 4 bondable IO cells (one per edge) + PFILL10 spacer on 400 x 400 um die.
    die_w_um, die_h_um = 400.0, 400.0
    die_w = round(die_w_um / layout.dbu)
    die_h = round(die_h_um / layout.dbu)
    placements = [
        ("Master_PCORNER", db.Trans(db.Trans.R0, 0, 0)),
        ("Master_PCORNER", db.Trans(db.Trans.R90, die_w, 0)),
        ("Master_PCORNER", db.Trans(db.Trans.R180, die_w, die_h)),
        ("Master_PCORNER", db.Trans(db.Trans.R270, 0, die_h)),
        ("Master_PDBSDU", db.Trans(db.Trans.R0, 185000, 0)),
        ("Master_PFILL10", db.Trans(db.Trans.R0, 215000, 0)),
        ("Master_PVDD1", db.Trans(db.Trans.R90, die_w, 185000)),
        ("Master_POSCX", db.Trans(db.Trans.R180, 230000, die_h)),
        ("Master_PVSS1", db.Trans(db.Trans.R270, 0, 215000)),
    ]
    for name, trans in placements:
        top.insert(db.CellInstArray(layout.cell(name).cell_index(), trans))
    layout.write(str(design_gds))

    input_def = _write_def(tmp_path / "mini_chip.def", die_w_um, die_h_um)
    pdk = PDK(
        name="ics55-v2-live",
        bondpad_gds=_PDK_BONDPAD_GDS,
        klayout_sealring_script=_PDK_SEALRING_SCRIPT,
    )
    workspace, step = _make_chip_finish_workspace(
        tmp_path / "ws",
        design_name="mini_chip",
        input_gds=design_gds,
        input_def=input_def,
        pdk=pdk,
    )

    assert run_step(workspace, step) is True
    assert step.output.gds is not None
    out_gds = Path(step.output.gds)
    assert out_gds.is_file() and out_gds.stat().st_size > 0

    assert step.feature.step is not None
    payload = json.loads(Path(step.feature.step).read_text(encoding="utf-8"))
    assert payload["mode"] == "io_chip"
    assert payload["bondpads_placed"] == 4
    assert payload["bondpads_by_type"] == {
        STANDARD_BONDPAD_CELL: 3,
        OSC_BONDPAD_CELL: 1,
    }
    assert payload["sealring_generated"] is True
    assert payload["origin_shift_um"] == [30.0, 30.0]
    assert payload["inner_die_um"] == [400.0, 400.0]
    assert payload["outer_die_um"] == [460.0, 460.0]

    # Verify physical geometry of the finished GDS.
    finished = db.Layout()
    finished.read(str(out_gds))
    fin_top = finished.cell("mini_chip")

    # 1. Outer bounding box matches (inner_w + 60, inner_h + 60) = (460, 460) um.
    outer_bbox = fin_top.dbbox()
    assert outer_bbox.left == pytest.approx(0.0, abs=1e-3)
    assert outer_bbox.bottom == pytest.approx(0.0, abs=1e-3)
    assert outer_bbox.right == pytest.approx(460.0, abs=1e-3)
    assert outer_bbox.top == pytest.approx(460.0, abs=1e-3)

    # 2. Exact MET4 (84, 1) overlap between Master_PDBSDU PAD pin and PAD_P50_DUP_LINE_B.
    m4_layer = finished.find_layer(84, 1)
    pdbsdu_m4 = db.Region()
    bondpad_m4 = db.Region()
    for inst in fin_top.each_inst():
        cname = finished.cell_name(inst.cell_index)
        if cname == "Master_PDBSDU":
            pdbsdu_m4 += db.Region(finished.cell(cname).begin_shapes_rec(m4_layer)).transformed(
                inst.cplx_trans
            )
        elif cname == STANDARD_BONDPAD_CELL and inst.trans.rot == 0:
            bondpad_m4 += db.Region(finished.cell(cname).begin_shapes_rec(m4_layer)).transformed(
                inst.cplx_trans
            )
    overlap = pdbsdu_m4 & bondpad_m4
    assert not overlap.is_empty()
    # Expected MET4 stitch box: 21.0 um x 3.815 um = 80.115 um^2 (in dbu^2: 80_115_000).
    assert overlap.area() == pytest.approx(21000 * 3815, rel=0.05)

    # 3. Passivation (124, 1) opening count == 5 (3 standard pads + 2 on POSCX).
    pa_layer = finished.find_layer(124, 1)
    assert pa_layer >= 0
    pa_openings = list(db.Region(fin_top.begin_shapes_rec(pa_layer)).merged().each())
    assert len(pa_openings) == 5

    # 4. SRINGBLK (354, 13) present with zero overlap against shifted IO pad ring & bondpads.
    sringblk_layer = finished.find_layer(354, 13)
    assert sringblk_layer >= 0
    sringblk = db.Region(fin_top.begin_shapes_rec(sringblk_layer)).merged()
    assert not sringblk.is_empty()
    shifted_io_boxes = db.Region()
    for inst in fin_top.each_inst():
        cname = finished.cell_name(inst.cell_index)
        if cname != "ics55_sealring":
            shifted_io_boxes.insert(inst.bbox())
    assert (sringblk & shifted_io_boxes).is_empty()

    # 5. Checklist verifies chip_finish output GDS.
    items = post_harden_step_checklist_items(workspace, step)
    assert len(items) == 1
    assert items[0]["state"] == CheckState.PASS.value

    # 6. Live KLayout 0.30.7 DRC check on sealring generated via chip_finish (0 violations).
    if resolve_klayout_bin_or_none() is not None and _PDK_DRC_DECK.is_file():
        sr_only_in = tmp_path / "sr_frame_in.gds"
        sr_ly = db.Layout()
        sr_ly.dbu = 0.001
        sr_ly.create_cell("sr_frame")
        sr_ly.write(str(sr_only_in))
        sr_def = _write_def(tmp_path / "sr_frame.def", 240.0, 240.0)
        ws_sr, step_sr = _make_chip_finish_workspace(
            tmp_path / "ws_sr",
            design_name="sr_frame",
            input_gds=sr_only_in,
            input_def=sr_def,
            pdk=pdk,
            parameters={"chip_finish.force_sealring": True},
        )
        assert run_step(ws_sr, step_sr) is True
        drc_lyrdb = tmp_path / "sr_frame_drc.lyrdb"
        completed = run_klayout_batch(
            script=_PDK_DRC_DECK,
            rd_vars={
                "input": str(step_sr.output.gds),
                "topcell": "sr_frame",
                "report": str(drc_lyrdb),
                "feol": "true",
                "beol": "true",
                "offgrid": "true",
            },
            log_path=tmp_path / "sr_frame_drc.log",
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        report = parse_lyrdb(drc_lyrdb)
        assert report.total_violations == 0, report.by_category
