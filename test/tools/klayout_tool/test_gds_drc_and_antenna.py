"""Unit and live KLayout batch integration tests for gds_drc and gds_antenna."""

import json
import subprocess
from pathlib import Path

import pytest

from chipcompiler.data import (
    PDK,
    EccStep,
    FlowStepCategory,
    OriginDesign,
    SkippableStepEnum,
    StateEnum,
    ToolName,
    Workspace,
    get_pdk,
)
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.workspace import Flow, Parameters
from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items
from chipcompiler.tools.klayout_tool import build_step, build_step_space, run_step
from chipcompiler.tools.klayout_tool.cli import resolve_klayout_bin_or_none
from chipcompiler.tools.klayout_tool.drc import run_gds_antenna, run_gds_drc


def _live_pdk() -> PDK | None:
    """The ics55-v2 PDK resolved through ``ECC_PDK_ROOT``, or None when it is absent."""
    try:
        return get_pdk("ics55", validate=False)
    except (OSError, ValueError):
        return None


def _live_inputs() -> tuple[Path, Path, Path] | None:
    """The DRC deck, antenna deck and standard-cell GDS of the PDK, when all exist."""
    pdk = _live_pdk()
    if pdk is None or resolve_klayout_bin_or_none() is None:
        return None
    gds = next((path for path in pdk.gds if "9TSVT_basic" in path.name and path.is_file()), None)
    decks = (pdk.klayout_drc_deck, pdk.klayout_antenna_deck)
    if gds is None or any(deck is None or not deck.is_file() for deck in decks):
        return None
    assert pdk.klayout_drc_deck is not None and pdk.klayout_antenna_deck is not None
    return pdk.klayout_drc_deck, pdk.klayout_antenna_deck, gds


_CLEAN_LYRDB = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
 <description>ics55_drc</description>
 <top-cell>gcd</top-cell>
 <categories>
  <category><name>M1.S.1</name><description>MET1 space</description></category>
 </categories>
 <cells><cell><name>gcd</name></cell></cells>
 <items/>
</report-database>
"""

_DIRTY_DRC_LYRDB = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
 <description>ics55_drc</description>
 <top-cell>gcd</top-cell>
 <categories>
  <category><name>M1.S.1</name></category>
  <category><name>M1.W.1</name></category>
 </categories>
 <cells><cell><name>gcd</name></cell></cells>
 <items>
  <item><category>'M1.W.1'</category><cell>gcd</cell></item>
  <item><category>'M1.S.1'</category><cell>gcd</cell></item>
  <item><category>'M1.S.1'</category><cell>gcd</cell></item>
  <item><category>'M1.S.1'</category><cell>gcd</cell></item>
 </items>
</report-database>
"""

_DIRTY_ANT_LYRDB = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
 <description>ics55_antenna</description>
 <top-cell>gcd</top-cell>
 <categories>
  <category><name>ANT.M1</name></category>
 </categories>
 <cells><cell><name>gcd</name></cell></cells>
 <items>
  <item><category>'ANT.M1'</category><cell>gcd</cell></item>
 </items>
</report-database>
"""


def _make_workspace_and_step(
    tmp_path: Path,
    *,
    step_name: str,
    design_name: str = "gcd",
    top_module: str = "",
    input_gds: Path | None = None,
    drc_deck: Path | None = None,
    antenna_deck: Path | None = None,
    parameters: dict | None = None,
) -> tuple[Workspace, EccStep]:
    pdk = PDK(
        name="ics55-v2",
        klayout_drc_deck=drc_deck,
        klayout_antenna_deck=antenna_deck,
    )
    step_dir = tmp_path / f"step_{step_name}"
    step_entry: FlowStepEntry = {
        "name": step_name,
        "tool": ToolName.KLAYOUT.value,
        "category": FlowStepCategory.CHECKER.value,
        "state": StateEnum.Success.value,
        "directory": step_dir.name,
    }
    flow = Flow(data={"steps": [step_entry]})
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name=design_name, top_module=top_module),
        pdk=pdk,
        flow=flow,
        parameters=Parameters(data=parameters or {}),
    )
    step = build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=None,
        input_verilog=None,
        step_directory=step_dir,
        input_gds=input_gds,
    )
    build_step_space(step)
    return workspace, step


def _step_dir(step: EccStep) -> Path:
    assert step.directory is not None
    return step.directory


def _fake_batch_runner(
    lyrdb_content: str | None,
    *,
    returncode: int = 0,
    captured: dict | None = None,
):
    def _runner(script, rd_vars, log_path, timeout_s=3600):
        if captured is not None:
            captured["script"] = Path(script)
            captured["rd_vars"] = dict(rd_vars)
            captured["log_path"] = Path(log_path)
            captured["timeout_s"] = timeout_s
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("klayout batch log\n", encoding="utf-8")
        if lyrdb_content is not None and "report" in rd_vars:
            report_path = Path(rd_vars["report"])
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(lyrdb_content, encoding="utf-8")
        return subprocess.CompletedProcess(
            args=["klayout", "-b", "-r", str(script)],
            returncode=returncode,
            stdout="",
            stderr="" if returncode == 0 else "klayout failure",
        )

    return _runner


def test_run_gds_drc_clean_and_checklist_pass(monkeypatch, tmp_path):
    input_gds = tmp_path / "gcd.gds"
    input_gds.write_bytes(b"fake-gds-bytes")
    deck = tmp_path / "ics55.drc"
    deck.write_text("# mock drc deck\n", encoding="utf-8")

    workspace, step = _make_workspace_and_step(
        tmp_path,
        step_name=SkippableStepEnum.GDS_DRC.value,
        input_gds=input_gds,
        drc_deck=deck,
    )
    captured: dict = {}
    monkeypatch.setattr(
        "chipcompiler.tools.klayout_tool.step_io.run_klayout_batch",
        _fake_batch_runner(_CLEAN_LYRDB, captured=captured),
    )

    assert run_step(workspace, step) is True
    assert captured["script"] == deck
    assert captured["rd_vars"]["input"] == str(input_gds)
    assert captured["rd_vars"]["topcell"] == "gcd"
    assert captured["rd_vars"]["feol"] == "true"
    assert captured["rd_vars"]["beol"] == "true"
    assert captured["rd_vars"]["offgrid"] == "true"

    step_json = _step_dir(step) / "feature" / "gds_drc.step.json"
    payload = json.loads(step_json.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["step"] == "gds_drc"
    assert payload["tool"] == ToolName.KLAYOUT.value
    assert payload["report_lyrdb"] == "report/gcd_gds_drc.lyrdb"
    assert payload["total_violations"] == 0
    assert payload["violations_by_rule"] == {}
    assert payload["clean"] is True

    summary_rpt = _step_dir(step) / "report" / "gds_drc_summary.rpt"
    assert "No violations reported." in summary_rpt.read_text(encoding="utf-8")

    items = post_harden_step_checklist_items(workspace, step)
    assert [item["id"] for item in items] == ["qor.gds_drc.clean", "artifact.gds_drc.lyrdb"]
    assert all(item["state"] == "pass" and item["blocked"] is False for item in items)


def test_run_gds_drc_dirty_records_violations_and_blocks_qor_gate(monkeypatch, tmp_path):
    input_gds = tmp_path / "gcd.gds"
    input_gds.write_bytes(b"fake-gds-bytes")
    deck = tmp_path / "ics55.drc"
    deck.write_text("# mock drc deck\n", encoding="utf-8")

    workspace, step = _make_workspace_and_step(
        tmp_path,
        step_name=SkippableStepEnum.GDS_DRC.value,
        input_gds=input_gds,
        drc_deck=deck,
        parameters={
            "gds_drc": {
                "feol": False,
                "beol": True,
                "offgrid": False,
                "timeout_s": 120,
            }
        },
    )
    captured: dict = {}
    monkeypatch.setattr(
        "chipcompiler.tools.klayout_tool.step_io.run_klayout_batch",
        _fake_batch_runner(_DIRTY_DRC_LYRDB, captured=captured),
    )

    assert run_gds_drc(workspace, step) is True
    assert captured["rd_vars"]["feol"] == "false"
    assert captured["rd_vars"]["beol"] == "true"
    assert captured["rd_vars"]["offgrid"] == "false"
    assert captured["timeout_s"] == 120

    payload = json.loads(
        (_step_dir(step) / "feature" / "gds_drc.step.json").read_text(encoding="utf-8")
    )
    assert payload["total_violations"] == 4
    assert list(payload["violations_by_rule"].items()) == [("M1.S.1", 3), ("M1.W.1", 1)]
    assert payload["clean"] is False

    items = post_harden_step_checklist_items(workspace, step)
    gate = next(item for item in items if item["id"] == "qor.gds_drc.clean")
    artifact = next(item for item in items if item["id"] == "artifact.gds_drc.lyrdb")
    assert gate["state"] == "failed"
    assert gate["blocked"] is True
    assert artifact["state"] == "pass"


def test_run_gds_antenna_clean_and_dirty_gating(monkeypatch, tmp_path):
    input_gds = tmp_path / "gcd.gds"
    input_gds.write_bytes(b"fake-gds-bytes")
    deck = tmp_path / "ics55_ant.drc"
    deck.write_text("# mock ant deck\n", encoding="utf-8")

    workspace, step = _make_workspace_and_step(
        tmp_path,
        step_name=SkippableStepEnum.GDS_ANTENNA.value,
        input_gds=input_gds,
        antenna_deck=deck,
    )
    captured: dict = {}
    monkeypatch.setattr(
        "chipcompiler.tools.klayout_tool.step_io.run_klayout_batch",
        _fake_batch_runner(_CLEAN_LYRDB, captured=captured),
    )

    assert run_step(workspace, step) is True
    assert captured["script"] == deck
    assert set(captured["rd_vars"]) == {"input", "topcell", "report"}

    items = post_harden_step_checklist_items(workspace, step)
    assert [item["id"] for item in items] == [
        "qor.gds_antenna.clean",
        "artifact.gds_antenna.lyrdb",
    ]
    assert all(item["state"] == "pass" and item["blocked"] is False for item in items)

    monkeypatch.setattr(
        "chipcompiler.tools.klayout_tool.step_io.run_klayout_batch",
        _fake_batch_runner(_DIRTY_ANT_LYRDB),
    )
    assert run_gds_antenna(workspace, step) is True
    payload = json.loads(
        (_step_dir(step) / "feature" / "gds_antenna.step.json").read_text(encoding="utf-8")
    )
    assert payload["total_violations"] == 1
    assert payload["violations_by_rule"] == {"ANT.M1": 1}
    assert payload["clean"] is False

    items = post_harden_step_checklist_items(workspace, step)
    gate = next(item for item in items if item["id"] == "qor.gds_antenna.clean")
    assert gate["state"] == "failed"
    assert gate["blocked"] is True


def _gds_and_deck(tmp_path: Path) -> tuple[Path, Path]:
    input_gds = tmp_path / "gcd.gds"
    input_gds.write_bytes(b"fake-gds-bytes")
    deck = tmp_path / "ics55.drc"
    deck.write_text("# mock drc deck\n", encoding="utf-8")
    return input_gds, deck


def test_the_top_cell_is_the_top_module_not_the_design_name(monkeypatch, tmp_path):
    input_gds, deck = _gds_and_deck(tmp_path)
    workspace, step = _make_workspace_and_step(
        tmp_path,
        step_name=SkippableStepEnum.GDS_DRC.value,
        design_name="project",
        top_module="gcd_top",
        input_gds=input_gds,
        drc_deck=deck,
    )
    captured: dict = {}
    monkeypatch.setattr(
        "chipcompiler.tools.klayout_tool.step_io.run_klayout_batch",
        _fake_batch_runner(_CLEAN_LYRDB.replace("gcd", "gcd_top"), captured=captured),
    )

    assert run_gds_drc(workspace, step) is True
    assert captured["rd_vars"]["topcell"] == "gcd_top"
    payload = json.loads(
        (_step_dir(step) / "feature" / "gds_drc.step.json").read_text(encoding="utf-8")
    )
    assert payload["top_cell"] == "gcd_top"
    assert payload["report_lyrdb"] == "report/project_gds_drc.lyrdb"
    assert payload["report_summary"] == "report/gds_drc_summary.rpt"


def test_a_missing_deck_or_input_gds_raises(tmp_path):
    input_gds, deck = _gds_and_deck(tmp_path)
    workspace, step = _make_workspace_and_step(
        tmp_path / "no_deck",
        step_name=SkippableStepEnum.GDS_DRC.value,
        input_gds=input_gds,
        drc_deck=None,
    )
    with pytest.raises(ValueError, match="klayout_drc_deck is not configured"):
        run_gds_drc(workspace, step)
    assert not (_step_dir(step) / "feature" / "gds_drc.step.json").exists()

    workspace, step = _make_workspace_and_step(
        tmp_path / "missing_deck",
        step_name=SkippableStepEnum.GDS_ANTENNA.value,
        input_gds=input_gds,
        antenna_deck=tmp_path / "absent.drc",
    )
    with pytest.raises(FileNotFoundError, match="klayout_antenna_deck not found"):
        run_gds_antenna(workspace, step)

    workspace, step = _make_workspace_and_step(
        tmp_path / "no_gds",
        step_name=SkippableStepEnum.GDS_DRC.value,
        input_gds=tmp_path / "missing.gds",
        drc_deck=deck,
    )
    with pytest.raises(FileNotFoundError, match="input GDS is missing or empty"):
        run_gds_drc(workspace, step)


def test_a_failed_run_removes_stale_outputs_and_blocks_the_checklist(monkeypatch, tmp_path):
    input_gds, deck = _gds_and_deck(tmp_path)
    workspace, step = _make_workspace_and_step(
        tmp_path,
        step_name=SkippableStepEnum.GDS_DRC.value,
        input_gds=input_gds,
        drc_deck=deck,
    )
    stale = [
        _step_dir(step) / "feature" / "gds_drc.step.json",
        _step_dir(step) / "report" / "gds_drc_summary.rpt",
        _step_dir(step) / "report" / "gcd_gds_drc.lyrdb",
    ]
    for path in stale:
        path.write_text('{"clean": true, "total_violations": 0}\n', encoding="utf-8")
    monkeypatch.setattr(
        "chipcompiler.tools.klayout_tool.step_io.run_klayout_batch",
        _fake_batch_runner(None, returncode=1),
    )

    with pytest.raises(RuntimeError, match="exited with status 1"):
        run_gds_drc(workspace, step)
    assert not any(path.exists() for path in stale)
    items = post_harden_step_checklist_items(workspace, step)
    assert all(item["blocked"] is True for item in items)


def test_a_corrupt_lyrdb_raises(monkeypatch, tmp_path):
    input_gds, deck = _gds_and_deck(tmp_path)
    workspace, step = _make_workspace_and_step(
        tmp_path,
        step_name=SkippableStepEnum.GDS_ANTENNA.value,
        input_gds=input_gds,
        antenna_deck=deck,
    )
    monkeypatch.setattr(
        "chipcompiler.tools.klayout_tool.step_io.run_klayout_batch",
        _fake_batch_runner("<report-database><broken"),
    )
    with pytest.raises(ValueError):
        run_gds_antenna(workspace, step)
    assert not (_step_dir(step) / "feature" / "gds_antenna.step.json").exists()


@pytest.mark.parametrize(
    ("step_name", "option", "value"),
    [
        ("gds_drc", "feol", "maybe"),
        ("gds_drc", "beol", 1),
        ("gds_drc", "timeout_s", "abc"),
        ("gds_antenna", "timeout_s", 0),
    ],
)
def test_invalid_options_raise_before_klayout_runs(monkeypatch, tmp_path, step_name, option, value):
    input_gds, deck = _gds_and_deck(tmp_path)
    workspace, step = _make_workspace_and_step(
        tmp_path,
        step_name=step_name,
        input_gds=input_gds,
        drc_deck=deck,
        antenna_deck=deck,
        parameters={step_name: {option: value}},
    )
    captured: dict = {}
    monkeypatch.setattr(
        "chipcompiler.tools.klayout_tool.step_io.run_klayout_batch",
        _fake_batch_runner(_CLEAN_LYRDB, captured=captured),
    )
    handler = run_gds_drc if step_name == "gds_drc" else run_gds_antenna
    with pytest.raises(ValueError, match=f"option {option} must be"):
        handler(workspace, step)
    assert not captured


_LIVE = _live_inputs()
_LIVE_SKIP_REASON = "Requires KLayout and the ics55-v2 PDK decks/GDS (set ECC_PDK_ROOT)"
_ICS55_DRC_DECK, _ICS55_ANT_DECK, _ICS55_SVT_GDS = _LIVE or (Path(), Path(), Path())
_HAS_LIVE_DEPS = _LIVE is not None


@pytest.mark.skipif(not _HAS_LIVE_DEPS, reason=_LIVE_SKIP_REASON)
def test_live_klayout_clean_invx1_passes_drc_and_antenna(tmp_path):
    ws_drc, step_drc = _make_workspace_and_step(
        tmp_path / "drc",
        step_name=SkippableStepEnum.GDS_DRC.value,
        design_name="gcd",
        top_module="INVX1_9TSVT",
        input_gds=_ICS55_SVT_GDS,
        drc_deck=_ICS55_DRC_DECK,
    )
    assert run_step(ws_drc, step_drc) is True
    drc_payload = json.loads(
        (_step_dir(step_drc) / "feature" / "gds_drc.step.json").read_text(encoding="utf-8")
    )
    assert drc_payload["total_violations"] == 0
    assert drc_payload["clean"] is True
    drc_items = post_harden_step_checklist_items(ws_drc, step_drc)
    assert all(item["state"] == "pass" and item["blocked"] is False for item in drc_items)

    ws_ant, step_ant = _make_workspace_and_step(
        tmp_path / "ant",
        step_name=SkippableStepEnum.GDS_ANTENNA.value,
        design_name="gcd",
        top_module="INVX1_9TSVT",
        input_gds=_ICS55_SVT_GDS,
        antenna_deck=_ICS55_ANT_DECK,
    )
    assert run_step(ws_ant, step_ant) is True
    ant_payload = json.loads(
        (_step_dir(step_ant) / "feature" / "gds_antenna.step.json").read_text(encoding="utf-8")
    )
    assert ant_payload["total_violations"] == 0
    assert ant_payload["clean"] is True
    ant_items = post_harden_step_checklist_items(ws_ant, step_ant)
    assert all(item["state"] == "pass" and item["blocked"] is False for item in ant_items)


@pytest.mark.skipif(not _HAS_LIVE_DEPS, reason=_LIVE_SKIP_REASON)
def test_live_klayout_detects_m1_spacing_drc_violation(tmp_path):
    klayout_db = pytest.importorskip("klayout.db")

    gds_path = tmp_path / "m1_violation.gds"
    layout = klayout_db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("m1_bad")
    m1 = layout.layer(81, 1)
    # Two 0.10 x 0.50 um M1 bars separated by 0.04 um (< 0.09 um M1.S.1 rule).
    top.shapes(m1).insert(klayout_db.Box(0, 0, 100, 500))
    top.shapes(m1).insert(klayout_db.Box(140, 0, 240, 500))
    layout.write(str(gds_path))

    workspace, step = _make_workspace_and_step(
        tmp_path / "run",
        step_name=SkippableStepEnum.GDS_DRC.value,
        design_name="gcd",
        top_module="m1_bad",
        input_gds=gds_path,
        drc_deck=_ICS55_DRC_DECK,
    )
    assert run_step(workspace, step) is True
    payload = json.loads(
        (_step_dir(step) / "feature" / "gds_drc.step.json").read_text(encoding="utf-8")
    )
    assert payload["total_violations"] >= 1
    assert "M1.S.1" in payload["violations_by_rule"]
    assert payload["clean"] is False

    items = post_harden_step_checklist_items(workspace, step)
    gate = next(item for item in items if item["id"] == "qor.gds_drc.clean")
    assert gate["state"] == "failed"
    assert gate["blocked"] is True


@pytest.mark.skipif(not _HAS_LIVE_DEPS, reason=_LIVE_SKIP_REASON)
def test_live_klayout_detects_m1_antenna_violation(tmp_path):
    klayout_db = pytest.importorskip("klayout.db")

    gds_path = tmp_path / "ant_violation.gds"
    layout = klayout_db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("ant_bad")
    act = layout.layer(2, 1)
    poly = layout.layer(41, 1)
    ct = layout.layer(72, 1)
    m1 = layout.layer(81, 1)

    # Gate area: 0.10 x 0.10 um = 0.01 um^2 (act & poly).
    top.shapes(act).insert(klayout_db.Box(0, 0, 100, 100))
    # Poly extends outside act to receive contact with no diffusion diode.
    top.shapes(poly).insert(klayout_db.Box(0, 0, 100, 400))
    top.shapes(ct).insert(klayout_db.Box(5, 250, 95, 340))
    # Large M1 polygon: 10.0 x 10.0 um = 100 um^2 -> ratio 10000 > 5000 (ANT.M1).
    top.shapes(m1).insert(klayout_db.Box(0, 200, 10000, 10200))
    layout.write(str(gds_path))

    workspace, step = _make_workspace_and_step(
        tmp_path / "run",
        step_name=SkippableStepEnum.GDS_ANTENNA.value,
        design_name="gcd",
        top_module="ant_bad",
        input_gds=gds_path,
        antenna_deck=_ICS55_ANT_DECK,
    )
    assert run_step(workspace, step) is True
    payload = json.loads(
        (_step_dir(step) / "feature" / "gds_antenna.step.json").read_text(encoding="utf-8")
    )
    assert payload["total_violations"] >= 1
    assert "ANT.M1" in payload["violations_by_rule"]
    assert payload["clean"] is False

    items = post_harden_step_checklist_items(workspace, step)
    gate = next(item for item in items if item["id"] == "qor.gds_antenna.clean")
    assert gate["state"] == "failed"
    assert gate["blocked"] is True


@pytest.mark.parametrize("klayout_signoff", [False, True])
def test_param_set_accepts_gds_drc_options_only_with_klayout_signoff(
    tmp_path, capsys, klayout_signoff
):
    from chipcompiler.cli import main as cli_main

    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "gcd.v").write_text("module gcd(input clk); endmodule\n")
    (tmp_path / "pdk").mkdir()
    (tmp_path / "pdk" / "VERSION").write_text("ics55-v2\n")
    (tmp_path / "ecc.toml").write_text(
        '[design]\nname = "gcd"\ntop = "gcd"\nrtl = ["rtl/gcd.v"]\nclock_port = "clk"\n'
        f'frequency_mhz = 100.0\n\n[pdk]\nname = "ics55"\nroot = "{tmp_path / "pdk"}"\n\n'
        f'[flow]\npreset = "rtl2gds"\nklayout_signoff = {str(klayout_signoff).lower()}\n'
    )

    rc = cli_main.run(
        ["param", "set", "gds_drc.beol", "false", "--project", str(tmp_path), "--plain"]
    )

    out = capsys.readouterr().out
    assert rc == (0 if klayout_signoff else 1), out
    assert ("parameter_not_in_flow" in out) is not klayout_signoff
