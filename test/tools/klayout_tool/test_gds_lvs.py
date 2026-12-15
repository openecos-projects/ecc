"""Unit and live KLayout 0.30.7 integration tests for post-harden GDS LVS."""

import gzip
import json
import subprocess
from pathlib import Path

import pytest

from chipcompiler.data import (
    PDK,
    EccStep,
    OriginDesign,
    SkippableStepEnum,
    ToolName,
    Workspace,
)
from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items
from chipcompiler.tools.klayout_tool.builder import build_step, build_step_space
from chipcompiler.tools.klayout_tool.cli import resolve_klayout_bin_or_none
from chipcompiler.tools.klayout_tool.gds_labels import (
    extract_def_port_labels,
    read_chip_finish_origin_shift,
    stamp_def_port_labels_on_gds,
)
from chipcompiler.tools.klayout_tool.lvs import run_gds_lvs
from chipcompiler.tools.klayout_tool.runner import run_step
from chipcompiler.tools.klayout_tool.spice_netlist import (
    generate_spice_netlist,
    load_global_connect,
)

_PR_PDK_1_ROOT = Path("/home/hp013579/ecos-work/prs_signoff/PR-PDK-1")
_ICS55_LVS_DECK = _PR_PDK_1_ROOT / "pv" / "klayout" / "lvs" / "ics55.lvs"
_ICS55_SVT_GDS = (
    _PR_PDK_1_ROOT
    / "IP"
    / "STD_cell"
    / "ICsprout55_SC9T_BASIC_SVT"
    / "gds"
    / "ICsprout55_9TSVT_basic.gds"
)
_ICS55_SVT_CDL = (
    _PR_PDK_1_ROOT
    / "IP"
    / "STD_cell"
    / "ICsprout55_SC9T_BASIC_SVT"
    / "cdl"
    / "ICsprout55_9TSVT_basic.cdl"
)

_MINI_BLOCK_DEF = """VERSION 5.8 ;
DIVIDERCHAR "/" ;
BUSBITCHARS "[]" ;
DESIGN mini_inv ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 2400 1800 ) ;
COMPONENTS 3 ;
- u_inv INVX1_9TSVT + PLACED ( 0 0 ) N ;
- u_fcap FILLCAP4_9TSVT + PLACED ( 600 0 ) N ;
- u_tap TAPX1_9TSVT + PLACED ( 1400 0 ) N ;
END COMPONENTS
PINS 2 ;
- A + NET A + DIRECTION INPUT + USE SIGNAL
  + LAYER MET1 ( -50 -50 ) ( 50 50 )
  + FIXED ( 100 800 ) N ;
- Y + NET Y + DIRECTION OUTPUT + USE SIGNAL
  + LAYER MET1 ( -50 -50 ) ( 50 50 )
  + FIXED ( 500 800 ) N ;
END PINS
SPECIALNETS 2 ;
- VDD ( * VDD ) ( * VNW ) + USE POWER
  + ROUTED MET1 100 ( 100 1800 ) ( 1500 * ) ;
- VSS ( * VSS ) ( * VPW ) + USE GROUND
  + ROUTED MET1 100 ( 100 0 ) ( 1500 * ) ;
END SPECIALNETS
NETS 2 ;
- A ( PIN A ) ( u_inv A ) ;
- Y ( PIN Y ) ( u_inv Y ) ;
END NETS
END DESIGN
"""


def test_spice_netlist_handles_fillcap_omits_physical_and_quotes_include(tmp_path):
    cdl_dir = tmp_path / "pdk-with-hyphen" / "cdl"
    cdl_dir.mkdir(parents=True)
    cdl_path = cdl_dir / "stdcells.cdl"
    cdl_path.write_text(
        ".SUBCKT INVX1_9TSVT A VDD VSS Y VNW VPW\n"
        "MNM0 Y A VSS VPW nm1p2_svt_lp W=470e-9 L=60e-9\n"
        "MPM0 Y A VDD VNW pm1p2_svt_lp W=590e-9 L=60e-9\n"
        ".ENDS\n"
        ".SUBCKT FILLCAP4_9TSVT VDD VSS VNW VPW\n"
        "MPM0 n1 n2 VDD VNW pm1p2_svt_lp W=590e-9 L=60e-9\n"
        "MNM0 n2 n1 VSS VPW nm1p2_svt_lp W=470e-9 L=60e-9\n"
        ".ENDS\n"
        ".SUBCKT FILL1_9TSVT VDD VSS VNW VPW\n"
        ".ENDS\n"
        ".SUBCKT TAPX1_9TSVT VDD VSS VNW VPW\n"
        ".ENDS\n",
        encoding="utf-8",
    )

    def_path = tmp_path / "block.def"
    def_path.write_text(
        "VERSION 5.8 ;\n"
        "DESIGN block ;\n"
        "UNITS DISTANCE MICRONS 1000 ;\n"
        "COMPONENTS 6 ;\n"
        "- u0 INVX1_9TSVT + PLACED ( 0 0 ) N ;\n"
        "- fcap0 FILLCAP4_9TSVT + PLACED ( 600 0 ) N ;\n"
        "- fill0 FILL1_9TSVT + PLACED ( 1400 0 ) N ;\n"
        "- tap0 TAPX1_9TSVT + PLACED ( 1600 0 ) N ;\n"
        "- c0 PCORNER + PLACED ( 0 0 ) N ;\n"
        "- pf0 PFILL10 + PLACED ( 100 0 ) N ;\n"
        "END COMPONENTS\n"
        "PINS 2 ;\n"
        "- A + NET A ;\n"
        "- Y + NET Y ;\n"
        "END PINS\n"
        "NETS 2 ;\n"
        "- A ( PIN A ) ( u0 A ) ;\n"
        "- Y ( PIN Y ) ( u0 Y ) ;\n"
        "END NETS\n"
        "END DESIGN\n",
        encoding="utf-8",
    )

    out_spice = tmp_path / "block.spice"
    res = generate_spice_netlist(def_path, [cdl_path], out_spice)
    text = out_spice.read_text(encoding="utf-8")

    assert f'.INCLUDE "{cdl_path.resolve()}"' in text
    assert ".SUBCKT block A Y VDD VSS" in text
    assert "Xu0 A VDD VSS Y VDD VSS INVX1_9TSVT" in text
    assert "Xfcap0 VDD VSS VDD VSS FILLCAP4_9TSVT" in text
    assert "FILL1_9TSVT" not in text
    assert "TAPX1_9TSVT" not in text
    assert "PCORNER" not in text
    assert "PFILL10" not in text
    assert res.emitted_instances == 2
    assert res.omitted_physical_instances == 4


def test_spice_netlist_io_supply_pads_and_floorplan_global_connect(tmp_path):
    io_cdl = tmp_path / "io.cdl"
    io_cdl.write_text(
        ".SUBCKT PVDD1 POC VDD VDDD VSS VSSD\n"
        "DD0 VDDD VDD dio_2p5_pp_nw_lp\n"
        ".ENDS\n"
        ".SUBCKT PVSS1 POC VDD VDDD VSS VSSD\n"
        "DD0 VSSD VSS dio_2p5_np_pw_lp\n"
        ".ENDS\n",
        encoding="utf-8",
    )
    def_path = tmp_path / "chip.def"
    def_path.write_text(
        "VERSION 5.8 ;\n"
        "DESIGN chip ;\n"
        "COMPONENTS 2 ;\n"
        "- io_vdd PVDD1 + PLACED ( 0 0 ) N ;\n"
        "- io_vss PVSS1 + PLACED ( 30000 0 ) N ;\n"
        "END COMPONENTS\n"
        "END DESIGN\n",
        encoding="utf-8",
    )

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "floorplan_ecc.json").write_text(
        json.dumps(
            {
                "pdn_generator": {
                    "global_connect": [
                        {"net_name": "VDD_CORE", "instance_pin_name": "VDD"},
                        {"net_name": "VSS_CORE", "instance_pin_name": "VSS"},
                        {"net_name": "VDD_IO", "instance_pin_name": "VDDD"},
                        {"net_name": "VSS_IO", "instance_pin_name": "VSSD"},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="chip"))
    gc = load_global_connect(workspace)

    out_spice = tmp_path / "chip.spice"
    generate_spice_netlist(def_path, [io_cdl], out_spice, global_connect=gc)
    text = out_spice.read_text(encoding="utf-8")

    assert "Xio_vdd POC VDD_CORE VDD_IO VSS_CORE VSS_IO PVDD1" in text
    assert "Xio_vss POC VDD_CORE VDD_IO VSS_CORE VSS_IO PVSS1" in text
    assert ".SUBCKT chip POC VDD_CORE VDD_IO VSS_CORE VSS_IO" in text


def test_spice_netlist_fails_closed_on_unknown_active_cell(tmp_path):
    cdl_path = tmp_path / "empty.cdl"
    cdl_path.write_text(
        ".SUBCKT INVX1_9TSVT A VDD VSS Y VNW VPW\nM0 Y A VSS VPW nm\n.ENDS\n",
        encoding="utf-8",
    )
    def_path = tmp_path / "bad.def"
    def_path.write_text(
        "VERSION 5.8 ;\n"
        "DESIGN bad ;\n"
        "COMPONENTS 1 ;\n"
        "- u_mystery UNKNOWN_MACRO_X1 + PLACED ( 0 0 ) N ;\n"
        "END COMPONENTS\n"
        "END DESIGN\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="UNKNOWN_MACRO_X1"):
        generate_spice_netlist(def_path, [cdl_path], tmp_path / "bad.spice")


def test_gds_labels_stamps_datatype_6_with_chip_finish_origin_shift(tmp_path):
    db = pytest.importorskip("klayout.db")

    ly = db.Layout()
    ly.dbu = 0.001
    top = ly.create_cell("mini_inv")
    top.shapes(ly.layer(81, 1)).insert(db.Box(0, 0, 2400, 1800))
    in_gds = tmp_path / "in.gds"
    ly.write(str(in_gds))

    def_path = tmp_path / "mini_inv.def"
    def_path.write_text(_MINI_BLOCK_DEF, encoding="utf-8")

    # Simulate chip_finish +30.0 um origin shift metadata in workspace.
    cf_feature = tmp_path / "23_chip_finish_klayout" / "feature"
    cf_feature.mkdir(parents=True)
    (cf_feature / "chip_finish.step.json").write_text(
        json.dumps({"origin_shift_um": [30.0, 30.0]}),
        encoding="utf-8",
    )
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="mini_inv"))
    shift = read_chip_finish_origin_shift(workspace)
    assert shift == (30.0, 30.0)

    raw_labels = extract_def_port_labels(def_path)
    assert {lbl.name for lbl in raw_labels} == {"A", "Y", "VDD", "VSS"}

    out_gds = tmp_path / "labeled.gds"
    stamped = stamp_def_port_labels_on_gds(
        in_gds, def_path, out_gds, "mini_inv", origin_shift_um=shift
    )
    assert len(stamped) == 4

    # Verify input GDS was not mutated.
    ly_in = db.Layout()
    ly_in.read(str(in_gds))
    assert ly_in.find_layer(81, 6) is None

    # Verify output GDS has shifted datatype-6 text labels on MET1 (81, 6).
    ly_out = db.Layout()
    ly_out.read(str(out_gds))
    text_li = ly_out.find_layer(81, 6)
    assert text_li is not None
    texts = {
        s.text.string: (round(s.text.x * ly_out.dbu, 3), round(s.text.y * ly_out.dbu, 3))
        for s in ly_out.cell("mini_inv").shapes(text_li).each()
        if s.is_text()
    }
    assert texts["A"] == (30.1, 30.8)
    assert texts["Y"] == (30.5, 30.8)
    assert texts["VDD"] == (30.8, 31.8)
    assert texts["VSS"] == (30.8, 30.0)


def test_gzipped_def_and_cdl_supported_for_netlist_and_labels(tmp_path):
    db = pytest.importorskip("klayout.db")

    cdl_gz = tmp_path / "stdcells.cdl.gz"
    with gzip.open(cdl_gz, "wt", encoding="utf-8") as handle:
        handle.write(
            ".SUBCKT INVX1_9TSVT A VDD VSS Y VNW VPW\n"
            "MNM0 Y A VSS VPW nm1p2_svt_lp W=470e-9 L=60e-9\n"
            "MPM0 Y A VDD VNW pm1p2_svt_lp W=590e-9 L=60e-9\n"
            ".ENDS\n"
            ".SUBCKT FILLCAP4_9TSVT VDD VSS VNW VPW\n"
            "MPM0 n1 n2 VDD VNW pm1p2_svt_lp W=590e-9 L=60e-9\n"
            ".ENDS\n"
            ".SUBCKT TAPX1_9TSVT VDD VSS VNW VPW\n"
            ".ENDS\n"
        )

    def_gz = tmp_path / "mini_inv.def.gz"
    with gzip.open(def_gz, "wt", encoding="utf-8") as handle:
        handle.write(_MINI_BLOCK_DEF)

    spice_out = tmp_path / "mini_inv.spice"
    res = generate_spice_netlist(def_gz, [cdl_gz], spice_out)
    assert res.emitted_instances == 2
    assert res.omitted_physical_instances == 1
    assert "Xu_inv A VDD VSS Y VDD VSS INVX1_9TSVT" in spice_out.read_text(encoding="utf-8")

    labels = extract_def_port_labels(def_gz)
    assert {lbl.name for lbl in labels} == {"A", "Y", "VDD", "VSS"}

    ly = db.Layout()
    ly.dbu = 0.001
    ly.create_cell("mini_inv")
    in_gds = tmp_path / "in.gds"
    ly.write(str(in_gds))
    out_gds = tmp_path / "out.gds"
    stamped = stamp_def_port_labels_on_gds(in_gds, def_gz, out_gds, "mini_inv")
    assert len(stamped) == 4


def test_run_gds_lvs_preconditions_and_nonzero_exit_fail_closed(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="mini_inv"))
    step = EccStep(
        name=SkippableStepEnum.GDS_LVS.value,
        tool=ToolName.KLAYOUT.value,
        directory=tmp_path / "lvs_step",
    )
    with pytest.raises(FileNotFoundError, match="input GDS"):
        run_gds_lvs(workspace, step)

    db = pytest.importorskip("klayout.db")
    ly = db.Layout()
    ly.dbu = 0.001
    ly.create_cell("mini_inv")
    in_gds = tmp_path / "in.gds"
    ly.write(str(in_gds))
    in_def = tmp_path / "in.def"
    in_def.write_text(_MINI_BLOCK_DEF, encoding="utf-8")
    deck = tmp_path / "ics55.lvs"
    deck.write_text("# dummy\n", encoding="utf-8")
    cdl = tmp_path / "std.cdl"
    cdl.write_text(
        ".SUBCKT INVX1_9TSVT A VDD VSS Y VNW VPW\nM0 Y A VSS VPW nm\n.ENDS\n"
        ".SUBCKT FILLCAP4_9TSVT VDD VSS VNW VPW\nM0 n1 n2 VSS VPW nm\n.ENDS\n"
        ".SUBCKT TAPX1_9TSVT VDD VSS VNW VPW\n.ENDS\n",
        encoding="utf-8",
    )

    workspace.pdk = PDK(name="ics55-v2", klayout_lvs_deck=deck, cdl=[cdl])
    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.GDS_LVS.value,
        input_def=in_def,
        input_verilog=None,
        input_gds=in_gds,
        step_directory=tmp_path / "lvs_step",
    )
    build_step_space(step)

    monkeypatch.setattr(
        "chipcompiler.tools.klayout_tool.lvs.run_klayout_batch",
        lambda **_kwargs: subprocess.CompletedProcess(args=["klayout"], returncode=1),
    )
    assert run_gds_lvs(workspace, step) is False
    assert not (tmp_path / "lvs_step" / "feature" / "gds_lvs.step.json").exists()


def _build_mini_inv_gds(out_gds: Path, *, inject_short: bool = False) -> None:
    import klayout.db as db

    ly = db.Layout()
    ly.read(str(_ICS55_SVT_GDS))
    inv_cell = ly.cell("INVX1_9TSVT")
    fcap_cell = ly.cell("FILLCAP4_9TSVT")
    tap_cell = ly.cell("TAPX1_9TSVT")
    assert inv_cell is not None and fcap_cell is not None and tap_cell is not None

    top = ly.create_cell("mini_inv")
    top.insert(db.CellInstArray(inv_cell.cell_index(), db.Trans(0, 0)))
    top.insert(db.CellInstArray(fcap_cell.cell_index(), db.Trans(round(0.6 / ly.dbu), 0)))
    top.insert(db.CellInstArray(tap_cell.cell_index(), db.Trans(round(1.4 / ly.dbu), 0)))
    if inject_short:
        # Short input A (0.1, 0.8) to output Y (0.5, 0.8) on MET1 drawing (81, 1).
        m1_li = ly.layer(81, 1)
        top.shapes(m1_li).insert(
            db.Box(
                round(0.1 / ly.dbu),
                round(0.75 / ly.dbu),
                round(0.5 / ly.dbu),
                round(0.85 / ly.dbu),
            )
        )
    ly.write(str(out_gds))


@pytest.mark.skipif(
    resolve_klayout_bin_or_none() is None
    or not (_ICS55_LVS_DECK.is_file() and _ICS55_SVT_GDS.is_file() and _ICS55_SVT_CDL.is_file()),
    reason="Requires live KLayout binary (KLAYOUT_BIN) and PR-PDK-1 ICS55 assets",
)
@pytest.mark.parametrize("def_filename", ["mini_inv.def", "mini_inv.def.gz"])
def test_live_klayout_gds_lvs_match_and_mismatch_fail_closed(tmp_path, def_filename):
    pytest.importorskip("klayout.db")

    in_def = tmp_path / def_filename
    if def_filename.endswith(".gz"):
        with gzip.open(in_def, "wt", encoding="utf-8") as handle:
            handle.write(_MINI_BLOCK_DEF)
    else:
        in_def.write_text(_MINI_BLOCK_DEF, encoding="utf-8")

    pdk = PDK(
        name="ics55-v2",
        klayout_lvs_deck=_ICS55_LVS_DECK,
        cdl=[_ICS55_SVT_CDL],
    )

    # 1. Clean match: INVX1_9TSVT + FILLCAP4_9TSVT + TAPX1_9TSVT.
    clean_ws = Workspace(directory=tmp_path / "clean_ws", design=OriginDesign(name="mini_inv"))
    clean_ws.pdk = pdk
    clean_gds = tmp_path / "mini_inv_clean.gds"
    _build_mini_inv_gds(clean_gds, inject_short=False)

    clean_step = build_step(
        workspace=clean_ws,
        step_name=SkippableStepEnum.GDS_LVS.value,
        input_def=in_def,
        input_verilog=None,
        input_gds=clean_gds,
    )
    build_step_space(clean_step)
    assert run_step(clean_ws, clean_step) is True

    assert clean_step.feature.step is not None
    summary_path = Path(clean_step.feature.step)
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["matched"] is True
    assert summary["status"] == "Match"
    assert summary["layout_devices"] == 4
    assert summary["schematic_devices"] == 4
    assert summary["mismatched_circuits"] == []
    assert summary["emitted_instances"] == 2
    assert summary["omitted_physical_instances"] == 1
    assert summary["stamped_labels"] == 4

    checklist = post_harden_step_checklist_items(clean_ws, clean_step)
    gate = next(item for item in checklist if item["id"] == "qor.gds_lvs.clean")
    artifact = next(item for item in checklist if item["id"] == "artifact.gds_lvs.lvsdb")
    assert gate["state"] == "pass" and gate["blocked"] is False
    assert artifact["state"] == "pass" and artifact["blocked"] is False

    # 2. Injected short between A and Y -> Mismatch, qor.gds_lvs.clean fails closed.
    bad_ws = Workspace(directory=tmp_path / "bad_ws", design=OriginDesign(name="mini_inv"))
    bad_ws.pdk = pdk
    bad_gds = tmp_path / "mini_inv_short.gds"
    _build_mini_inv_gds(bad_gds, inject_short=True)

    bad_step = build_step(
        workspace=bad_ws,
        step_name=SkippableStepEnum.GDS_LVS.value,
        input_def=in_def,
        input_verilog=None,
        input_gds=bad_gds,
    )
    build_step_space(bad_step)
    assert run_step(bad_ws, bad_step) is True

    assert bad_step.feature.step is not None
    bad_summary = json.loads(Path(bad_step.feature.step).read_text(encoding="utf-8"))
    assert bad_summary["matched"] is False
    assert bad_summary["status"] == "Mismatch"
    assert bad_summary["mismatched_circuits"]

    bad_checklist = post_harden_step_checklist_items(bad_ws, bad_step)
    bad_gate = next(item for item in bad_checklist if item["id"] == "qor.gds_lvs.clean")
    assert bad_gate["state"] == "failed" and bad_gate["blocked"] is True
