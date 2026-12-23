"""Shared fixtures for the GDS LVS tests: a mini INVX1 block and a fake KLayout."""

import os
import subprocess
from pathlib import Path

import pytest

from chipcompiler.data import PDK, EccStep, OriginDesign, SkippableStepEnum, Workspace
from chipcompiler.tools.klayout_tool import step_io
from chipcompiler.tools.klayout_tool.builder import build_step, build_step_space
from chipcompiler.tools.klayout_tool.cli import resolve_klayout_bin_or_none

PDK_ROOT = Path(os.environ.get("ECC_PDK_ROOT") or "/nonexistent-ecc-pdk-root")
ICS55_LVS_DECK = PDK_ROOT / "pv" / "klayout" / "lvs" / "ics55.lvs"
ICS55_SVT_GDS = (
    PDK_ROOT
    / "IP"
    / "STD_cell"
    / "ICsprout55_SC9T_BASIC_SVT"
    / "gds"
    / "ICsprout55_9TSVT_basic.gds"
)
ICS55_SVT_CDL = (
    PDK_ROOT
    / "IP"
    / "STD_cell"
    / "ICsprout55_SC9T_BASIC_SVT"
    / "cdl"
    / "ICsprout55_9TSVT_basic.cdl"
)

MINI_BLOCK_DEF = """VERSION 5.8 ;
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


def lvs_setup(tmp_path: Path, *, top_module: str = "") -> tuple[Workspace, EccStep]:
    db = pytest.importorskip("klayout.db")
    ly = db.Layout()
    ly.dbu = 0.001
    ly.create_cell(top_module or "mini_inv")
    in_gds = tmp_path / "in.gds"
    ly.write(str(in_gds))
    in_def = tmp_path / "in.def"
    in_def.write_text(MINI_BLOCK_DEF, encoding="utf-8")
    deck = tmp_path / "ics55.lvs"
    deck.write_text("# dummy\n", encoding="utf-8")
    cdl = tmp_path / "std.cdl"
    cdl.write_text(
        ".SUBCKT INVX1_9TSVT A VDD VSS Y VNW VPW\nM0 Y A VSS VPW nm\n.ENDS\n"
        ".SUBCKT FILLCAP4_9TSVT VDD VSS VNW VPW\nM0 n1 n2 VSS VPW nm\n.ENDS\n"
        ".SUBCKT TAPX1_9TSVT VDD VSS VNW VPW\n.ENDS\n",
        encoding="utf-8",
    )
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="mini_inv", top_module=top_module),
        pdk=PDK(name="ics55-v2", klayout_lvs_deck=deck, cdl=[cdl]),
    )
    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.GDS_LVS.value,
        input_def=in_def,
        input_verilog=None,
        input_gds=in_gds,
        step_directory=tmp_path / "lvs_step",
    )
    build_step_space(step)
    return workspace, step


def fake_klayout(monkeypatch, *, returncode: int = 0, lvsdb: str | None = None) -> list[dict]:
    calls: list[dict] = []

    def run(script, rd_vars, log_path, timeout_s):
        calls.append({**rd_vars, "timeout_s": timeout_s})
        if lvsdb is not None:
            Path(rd_vars["report"]).write_text(lvsdb)
        return subprocess.CompletedProcess([str(script)], returncode, "", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", run)
    return calls


def build_mini_inv_gds(out_gds: Path, *, inject_short: bool = False) -> None:
    import klayout.db as db

    ly = db.Layout()
    ly.read(str(ICS55_SVT_GDS))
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


#: Live LVS needs the KLayout CLI and the ICS55 deck, GDS and CDL under ECC_PDK_ROOT.
LIVE_LVS_AVAILABLE = resolve_klayout_bin_or_none() is not None and (
    ICS55_LVS_DECK.is_file() and ICS55_SVT_GDS.is_file() and ICS55_SVT_CDL.is_file()
)
