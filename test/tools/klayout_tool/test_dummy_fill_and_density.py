"""Unit and live KLayout integration tests for dummy_fill and density_check."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from chipcompiler.data import (
    PDK,
    FlowStepCategory,
    OriginDesign,
    Parameters,
    SkippableStepEnum,
    StateEnum,
    ToolName,
    Workspace,
)
from chipcompiler.data.pdk import get_pdk
from chipcompiler.data.workspace import Flow, FlowStepEntry
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.tools.ecc.post_harden_checklist import (
    post_harden_step_checklist_items,
)
from chipcompiler.tools.klayout_tool import step_io
from chipcompiler.tools.klayout_tool.builder import build_step, build_step_space
from chipcompiler.tools.klayout_tool.cli import resolve_klayout_bin_or_none
from chipcompiler.tools.klayout_tool.runner import run_step

_CLEAN_DENSITY_LYRDB = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
  <description>ics55_density</description>
  <top-cell>top_chip</top-cell>
  <categories>
    <category><name>ACT_D_4_min</name></category>
    <category><name>MET1_D_1_min</name></category>
  </categories>
  <cells>
    <cell><name>top_chip</name></cell>
  </cells>
  <items/>
</report-database>
"""

_DIRTY_DENSITY_LYRDB = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
  <description>ics55_density</description>
  <top-cell>top_chip</top-cell>
  <categories>
    <category><name>ACT_D_4_min</name></category>
    <category><name>MET1_D_1_min</name></category>
  </categories>
  <cells>
    <cell><name>top_chip</name></cell>
  </cells>
  <items>
    <item><category>'MET1_D_1_min'</category><cell>top_chip</cell><values/></item>
    <item><category>'MET1_D_1_min'</category><cell>top_chip</cell><values/></item>
    <item><category>'ACT_D_4_min'</category><cell>top_chip</cell><values/></item>
  </items>
</report-database>
"""


def _write_minimal_gds(path: Path, topcell: str, *, with_fill_cells: bool = False) -> None:
    db = pytest.importorskip("klayout.db")
    layout = db.Layout()
    layout.dbu = 0.001
    top = layout.create_cell(topcell)
    top.shapes(layout.layer(351, 12)).insert(db.Box(0, 0, 250_000, 250_000))
    if with_fill_cells:
        pat = layout.create_cell("M1_DM_PAT")
        pat.shapes(layout.layer(81, 2)).insert(db.Box(-750, -750, 750, 750))
        holder = layout.create_cell("M1_DM_FILL")
        holder.insert(
            db.CellInstArray(
                pat.cell_index(), db.Trans(0, 0), db.Vector(2500, 0), db.Vector(0, 2500), 4, 3
            )
        )
        top.insert(db.CellInstArray(holder.cell_index(), db.Trans(0, 0)))
    path.parent.mkdir(parents=True, exist_ok=True)
    layout.write(str(path))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_workspace(
    tmp_path: Path,
    *,
    design_name: str = "top_chip",
    pdk: PDK | None = None,
    params: dict | None = None,
    steps: list[FlowStepEntry] | None = None,
) -> Workspace:
    flow_steps: list[FlowStepEntry] = list(steps) if steps is not None else []
    return Workspace(
        directory=tmp_path,
        design=OriginDesign(name=design_name),
        pdk=pdk if pdk is not None else PDK(name="mock"),
        parameters=Parameters(data=params or {}),
        flow=Flow(data={"steps": flow_steps}),
    )


def test_run_dummy_fill_mocked_writes_summary_and_preserves_prefill_gds(tmp_path, monkeypatch):
    prefill_gds = tmp_path / "harden" / "top_chip_harden.gds"
    _write_minimal_gds(prefill_gds, "top_chip", with_fill_cells=False)
    prefill_digest = _sha256(prefill_gds)

    filler_script = tmp_path / "filler.rb"
    filler_script.write_text("# mock filler\n", encoding="utf-8")

    workspace = _make_workspace(
        tmp_path,
        pdk=PDK(name="mock", klayout_filler_script=filler_script),
    )
    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.DUMMY_FILL.value,
        input_def=None,
        input_verilog=None,
        input_gds=prefill_gds,
        step_directory=tmp_path / "24_dummy_fill_klayout",
    )
    build_step_space(step)

    captured: dict[str, object] = {}

    def fake_batch(script, rd_vars, log_path, timeout_s=3600):
        captured["script"] = Path(script)
        captured["rd_vars"] = dict(rd_vars)
        captured["timeout_s"] = timeout_s
        Path(log_path).write_text("mock filler ok\n", encoding="utf-8")
        _write_minimal_gds(Path(rd_vars["output"]), rd_vars["topcell"], with_fill_cells=True)
        return subprocess.CompletedProcess(["klayout"], 0, "ok", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", fake_batch)

    assert run_step(workspace, step) is True
    assert captured["script"] == filler_script
    assert captured["rd_vars"] == {
        "input": str(prefill_gds),
        "output": str(step.output.gds),
        "topcell": "top_chip",
        "threads": "1",
    }
    assert _sha256(prefill_gds) == prefill_digest
    assert step.output.gds is not None and step.output.gds.is_file()
    assert step.feature.step is not None and step.feature.step.is_file()

    payload = json.loads(step.feature.step.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["step"] == SkippableStepEnum.DUMMY_FILL.value
    assert payload["tool"] == ToolName.KLAYOUT.value
    assert payload["top_cell"] == "top_chip"
    assert "topcell" not in payload
    assert payload["fill_instances_by_cell"] == {"M1_DM_FILL": 12}
    assert payload["total_fill_instances"] == 12
    assert payload["output_gds"] == "output/top_chip_dummy_fill.gds"

    assert EngineFlow(workspace).check_step_result(step) is True
    checklist = post_harden_step_checklist_items(workspace, step)
    assert [item["id"] for item in checklist] == ["artifact.dummy_fill.gds"]
    assert checklist[0]["state"] == "pass"
    assert checklist[0]["blocked"] is False


def test_run_dummy_fill_fails_closed_on_missing_assets_inplace_or_nonzero_exit(
    tmp_path, monkeypatch
):
    prefill_gds = tmp_path / "harden" / "top_chip_harden.gds"
    _write_minimal_gds(prefill_gds, "top_chip")
    filler_script = tmp_path / "filler.rb"
    filler_script.write_text("# mock filler\n", encoding="utf-8")

    # Missing filler script in PDK -> FileNotFoundError.
    ws_no_script = _make_workspace(tmp_path, pdk=PDK(name="mock"))
    step_no_script = build_step(
        workspace=ws_no_script,
        step_name=SkippableStepEnum.DUMMY_FILL.value,
        input_def=None,
        input_verilog=None,
        input_gds=prefill_gds,
        step_directory=tmp_path / "24_dummy_fill_klayout",
    )
    with pytest.raises(ValueError, match="klayout_filler_script is not configured"):
        run_step(ws_no_script, step_no_script)

    # Missing input GDS -> FileNotFoundError.
    ws_ok = _make_workspace(tmp_path, pdk=PDK(name="mock", klayout_filler_script=filler_script))
    step_missing_gds = build_step(
        workspace=ws_ok,
        step_name=SkippableStepEnum.DUMMY_FILL.value,
        input_def=None,
        input_verilog=None,
        input_gds=tmp_path / "missing.gds",
        step_directory=tmp_path / "24_dummy_fill_klayout",
    )
    with pytest.raises(FileNotFoundError, match="input GDS"):
        run_step(ws_ok, step_missing_gds)

    # In-place output == input -> ValueError (protects pre-fill GDS).
    step_inplace = build_step(
        workspace=ws_ok,
        step_name=SkippableStepEnum.DUMMY_FILL.value,
        input_def=None,
        input_verilog=None,
        input_gds=prefill_gds,
        output_gds=prefill_gds,
        step_directory=tmp_path / "24_dummy_fill_klayout",
    )
    with pytest.raises(ValueError, match="must differ from pre-fill input GDS"):
        run_step(ws_ok, step_inplace)

    # Non-zero KLayout exit -> returns False and checklist fails closed.
    step_fail = build_step(
        workspace=ws_ok,
        step_name=SkippableStepEnum.DUMMY_FILL.value,
        input_def=None,
        input_verilog=None,
        input_gds=prefill_gds,
        step_directory=tmp_path / "24_dummy_fill_klayout",
    )
    build_step_space(step_fail)

    monkeypatch.setattr(
        step_io,
        "run_klayout_batch",
        lambda *_a, **_kw: subprocess.CompletedProcess(["klayout"], 1, "", "boom"),
    )
    with pytest.raises(RuntimeError, match="exited with status 1"):
        run_step(ws_ok, step_fail)
    assert step_fail.feature.step is not None and not step_fail.feature.step.exists()
    checklist = post_harden_step_checklist_items(ws_ok, step_fail)
    assert checklist[0]["blocked"] is True


def test_run_density_check_mocked_clean_and_dirty_gating(tmp_path, monkeypatch):
    input_gds = tmp_path / "top_chip.gds"
    input_gds.write_bytes(b"mock-gds")
    density_deck = tmp_path / "ics55_density.drc"
    density_deck.write_text("# mock density deck\n", encoding="utf-8")

    step_dir = tmp_path / "26_density_check_klayout"
    density_entry: FlowStepEntry = {
        "name": SkippableStepEnum.DENSITY_CHECK.value,
        "tool": ToolName.KLAYOUT.value,
        "category": FlowStepCategory.CHECKER.value,
        "state": StateEnum.Success.value,
        "directory": step_dir.name,
    }
    workspace = _make_workspace(
        tmp_path,
        pdk=PDK(name="mock", klayout_density_deck=density_deck),
        params={"density_check": {"window_step": 50.0, "threads": 2}},
        steps=[density_entry],
    )
    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.DENSITY_CHECK.value,
        input_def=None,
        input_verilog=None,
        input_gds=input_gds,
        step_directory=step_dir,
    )
    build_step_space(step)

    # 1. Clean density run.
    captured_rd: dict[str, str] = {}

    def fake_clean(script, rd_vars, log_path, timeout_s=3600):
        _ = (script, timeout_s)
        captured_rd.update(rd_vars)
        Path(log_path).write_text("ok\n", encoding="utf-8")
        Path(rd_vars["report"]).write_text(_CLEAN_DENSITY_LYRDB, encoding="utf-8")
        return subprocess.CompletedProcess(["klayout"], 0, "ok", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", fake_clean)
    assert run_step(workspace, step) is True
    assert captured_rd["window_step"] == "50"
    assert captured_rd["thr"] == "2"

    assert step.feature.step is not None
    clean_payload = json.loads(step.feature.step.read_text(encoding="utf-8"))
    assert clean_payload["total_violations"] == 0
    assert clean_payload["clean"] is True
    assert clean_payload["violations_by_rule"] == {}
    assert (step_dir / "report" / "density_check_summary.rpt").is_file()
    assert "Status:           CLEAN" in (
        step_dir / "report" / "density_check_summary.rpt"
    ).read_text(encoding="utf-8")

    assert EngineFlow(workspace).check_step_result(step) is True
    gate = next(
        item
        for item in post_harden_step_checklist_items(workspace, step)
        if item["id"] == "qor.density.clean"
    )
    assert gate["state"] == "pass"
    assert gate["blocked"] is False

    # 2. Dirty density run -> completes with clean=False and blocks qor.density.clean.
    def fake_dirty(script, rd_vars, log_path, timeout_s=3600):
        _ = (script, timeout_s)
        Path(log_path).write_text("ok\n", encoding="utf-8")
        Path(rd_vars["report"]).write_text(_DIRTY_DENSITY_LYRDB, encoding="utf-8")
        return subprocess.CompletedProcess(["klayout"], 0, "ok", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", fake_dirty)
    assert run_step(workspace, step) is True

    dirty_payload = json.loads(step.feature.step.read_text(encoding="utf-8"))
    assert dirty_payload["total_violations"] == 3
    assert dirty_payload["clean"] is False
    assert dirty_payload["violations_by_rule"] == {"MET1_D_1_min": 2, "ACT_D_4_min": 1}
    summary_text = (step_dir / "report" / "density_check_summary.rpt").read_text(encoding="utf-8")
    assert "Status:           VIOLATIONS" in summary_text
    assert "MET1_D_1_min  2" in summary_text
    assert "ACT_D_4_min   1" in summary_text

    failing_items = post_harden_step_checklist_items(workspace, step)
    fail_gate = next(item for item in failing_items if item["id"] == "qor.density.clean")
    assert fail_gate["state"] == "failed"
    assert fail_gate["blocked"] is True


def test_run_density_check_fails_closed_on_missing_deck_nonzero_and_corrupt_lyrdb(
    tmp_path, monkeypatch
):
    input_gds = tmp_path / "top_chip.gds"
    input_gds.write_bytes(b"mock-gds")
    density_deck = tmp_path / "ics55_density.drc"
    density_deck.write_text("# mock density deck\n", encoding="utf-8")

    # Missing density deck -> FileNotFoundError.
    ws_no_deck = _make_workspace(tmp_path, pdk=PDK(name="mock"))
    step_no_deck = build_step(
        workspace=ws_no_deck,
        step_name=SkippableStepEnum.DENSITY_CHECK.value,
        input_def=None,
        input_verilog=None,
        input_gds=input_gds,
        step_directory=tmp_path / "26_density_check_klayout",
    )
    with pytest.raises(ValueError, match="klayout_density_deck is not configured"):
        run_step(ws_no_deck, step_no_deck)

    workspace = _make_workspace(
        tmp_path,
        pdk=PDK(name="mock", klayout_density_deck=density_deck),
    )
    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.DENSITY_CHECK.value,
        input_def=None,
        input_verilog=None,
        input_gds=input_gds,
        step_directory=tmp_path / "26_density_check_klayout",
    )
    build_step_space(step)

    # Non-zero exit -> returns False and fails closed.
    monkeypatch.setattr(
        step_io,
        "run_klayout_batch",
        lambda *_a, **_kw: subprocess.CompletedProcess(["klayout"], 2, "", "crash"),
    )
    with pytest.raises(RuntimeError, match="exited with status 2"):
        run_step(workspace, step)
    assert step.feature.step is not None and not step.feature.step.exists()

    # Corrupt .lyrdb -> returns False and fails closed.
    def fake_corrupt(script, rd_vars, log_path, timeout_s=3600):
        _ = (script, timeout_s)
        Path(log_path).write_text("corrupt\n", encoding="utf-8")
        Path(rd_vars["report"]).write_text("<report-database><broken", encoding="utf-8")
        return subprocess.CompletedProcess(["klayout"], 0, "ok", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", fake_corrupt)
    with pytest.raises(ValueError):
        run_step(workspace, step)
    assert not step.feature.step.exists()
    checklist = post_harden_step_checklist_items(workspace, step)
    gate = next(item for item in checklist if item["id"] == "qor.density.clean")
    assert gate["state"] == "failed"
    assert gate["blocked"] is True


def _live_ics55_pdk() -> PDK:
    root = os.environ.get("ECC_PDK_ROOT", "").strip()
    if not root:
        pytest.skip("ECC_PDK_ROOT is not set")
    try:
        pdk = get_pdk("ics55", pdk_root=root, validate=False)
    except (OSError, ValueError) as exc:
        pytest.skip(f"ICS55 PDK is unavailable: {exc}")
    if pdk.klayout_filler_script is None or pdk.klayout_density_deck is None:
        pytest.skip("PDK has no KLayout filler script or density deck")
    return pdk


def test_live_klayout_dummy_fill_and_density_check_on_250um_frame(tmp_path):
    if resolve_klayout_bin_or_none() is None:
        pytest.skip("requires the KLayout CLI (KLAYOUT_BIN)")
    pdk = _live_ics55_pdk()
    assert pdk.klayout_filler_script is not None and pdk.klayout_filler_script.is_file()
    assert pdk.klayout_density_deck is not None and pdk.klayout_density_deck.is_file()

    design_name = "DENSITY_FRAME"
    prefill_gds = tmp_path / "22_harden_ecc" / "output" / f"{design_name}_harden.gds"
    _write_minimal_gds(prefill_gds, design_name, with_fill_cells=False)
    prefill_digest = _sha256(prefill_gds)

    workspace = _make_workspace(tmp_path, design_name=design_name, pdk=pdk)

    # 1. Pre-fill density check must fail global/window minimum density rules.
    pre_density_step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.DENSITY_CHECK.value,
        input_def=None,
        input_verilog=None,
        input_gds=prefill_gds,
        step_directory=tmp_path / "pre_density_check",
    )
    build_step_space(pre_density_step)
    assert run_step(workspace, pre_density_step) is True

    assert pre_density_step.feature.step is not None
    pre_payload = json.loads(pre_density_step.feature.step.read_text(encoding="utf-8"))
    assert pre_payload["total_violations"] > 0
    assert pre_payload["clean"] is False
    assert "ACT_D_4_min" in pre_payload["violations_by_rule"]
    assert "PO_D_1_min" in pre_payload["violations_by_rule"]
    assert "MET1_D_1_min" in pre_payload["violations_by_rule"]

    pre_checklist = post_harden_step_checklist_items(workspace, pre_density_step)
    pre_gate = next(item for item in pre_checklist if item["id"] == "qor.density.clean")
    assert pre_gate["state"] == "failed"
    assert pre_gate["blocked"] is True

    # 2. Run dummy_fill -> produces filled GDS while keeping pre-fill GDS intact.
    fill_step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.DUMMY_FILL.value,
        input_def=None,
        input_verilog=None,
        input_gds=prefill_gds,
        step_directory=tmp_path / "24_dummy_fill_klayout",
    )
    build_step_space(fill_step)
    assert run_step(workspace, fill_step) is True

    assert _sha256(prefill_gds) == prefill_digest
    assert fill_step.output.gds is not None and fill_step.output.gds.is_file()
    assert fill_step.feature.step is not None
    fill_payload = json.loads(fill_step.feature.step.read_text(encoding="utf-8"))
    assert fill_payload["total_fill_instances"] > 0
    for expected_cell in (
        "ACT_DM_FILL",
        "POLY_DM_FILL",
        "M1_DM_FILL",
        "M2_DM_FILL",
        "M3_DM_FILL",
        "M4_DM_FILL",
        "M5_DM_FILL",
        "T4M2_DM_FILL",
    ):
        assert fill_payload["fill_instances_by_cell"].get(expected_cell, 0) > 0
    assert EngineFlow(workspace).check_step_result(fill_step) is True

    # 3. Post-fill density check must drop to 0 violations and pass qor.density.clean.
    post_density_step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.DENSITY_CHECK.value,
        input_def=None,
        input_verilog=None,
        input_gds=fill_step.output.gds,
        step_directory=tmp_path / "26_density_check_klayout",
    )
    build_step_space(post_density_step)
    assert run_step(workspace, post_density_step) is True

    assert post_density_step.feature.step is not None
    post_payload = json.loads(post_density_step.feature.step.read_text(encoding="utf-8"))
    assert post_payload["total_violations"] == 0, post_payload["violations_by_rule"]
    assert post_payload["clean"] is True
    assert EngineFlow(workspace).check_step_result(post_density_step) is True

    post_checklist = post_harden_step_checklist_items(workspace, post_density_step)
    post_gate = next(item for item in post_checklist if item["id"] == "qor.density.clean")
    post_art = next(item for item in post_checklist if item["id"] == "artifact.density_check.lyrdb")
    assert post_gate["state"] == "pass"
    assert post_gate["blocked"] is False
    assert post_art["state"] == "pass"
    assert post_art["blocked"] is False


def _fill_workspace(tmp_path: Path, top_module: str = ""):
    prefill_gds = tmp_path / "harden" / "gcd_harden.gds"
    _write_minimal_gds(prefill_gds, "gcd_top")
    filler_script = tmp_path / "filler.rb"
    filler_script.write_text("# mock filler\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module=top_module),
        pdk=PDK(name="mock", klayout_filler_script=filler_script),
        parameters=Parameters(data={}),
        flow=Flow(data={"steps": []}),
    )
    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.DUMMY_FILL.value,
        input_def=None,
        input_verilog=None,
        input_gds=prefill_gds,
        step_directory=tmp_path / "24_dummy_fill_klayout",
    )
    build_step_space(step)
    return workspace, step


def test_dummy_fill_uses_top_module_not_design_name(tmp_path, monkeypatch):
    workspace, step = _fill_workspace(tmp_path, top_module="gcd_top")
    seen: dict[str, str] = {}

    def fake_batch(script, rd_vars, log_path, timeout_s=3600):
        seen.update(rd_vars)
        _write_minimal_gds(Path(rd_vars["output"]), "gcd_top", with_fill_cells=True)
        return subprocess.CompletedProcess(["klayout"], 0, "", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", fake_batch)

    assert run_step(workspace, step) is True
    assert seen["topcell"] == "gcd_top"
    assert step.feature.step is not None
    assert json.loads(step.feature.step.read_text(encoding="utf-8"))["top_cell"] == "gcd_top"


def test_dummy_fill_failure_removes_stale_filled_gds_and_summary(tmp_path, monkeypatch):
    workspace, step = _fill_workspace(tmp_path, top_module="gcd_top")
    assert step.output.gds is not None and step.feature.step is not None
    _write_minimal_gds(step.output.gds, "gcd_top", with_fill_cells=True)
    step.feature.step.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        step_io,
        "run_klayout_batch",
        lambda *_a, **_kw: subprocess.CompletedProcess(["klayout"], 1, "", ""),
    )
    with pytest.raises(RuntimeError, match="exited with status 1"):
        run_step(workspace, step)

    assert not step.output.gds.exists()
    assert not step.feature.step.exists()


def test_dummy_fill_wrong_top_cell_discards_the_filled_gds(tmp_path, monkeypatch):
    workspace, step = _fill_workspace(tmp_path, top_module="gcd_top")

    def fake_batch(script, rd_vars, log_path, timeout_s=3600):
        _write_minimal_gds(Path(rd_vars["output"]), "gcd", with_fill_cells=True)
        return subprocess.CompletedProcess(["klayout"], 0, "", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", fake_batch)
    with pytest.raises(ValueError, match="'gcd_top' not found"):
        run_step(workspace, step)

    assert step.output.gds is not None and not step.output.gds.exists()


def test_dummy_fill_timeout_raises(tmp_path, monkeypatch):
    workspace, step = _fill_workspace(tmp_path)

    def fake_batch(script, rd_vars, log_path, timeout_s=3600):
        raise subprocess.TimeoutExpired(["klayout"], timeout_s)

    monkeypatch.setattr(step_io, "run_klayout_batch", fake_batch)
    with pytest.raises(RuntimeError, match="timed out"):
        run_step(workspace, step)


def test_dummy_fill_json_write_failure_is_a_failure(tmp_path, monkeypatch):
    workspace, step = _fill_workspace(tmp_path, top_module="gcd_top")

    def fake_batch(script, rd_vars, log_path, timeout_s=3600):
        _write_minimal_gds(Path(rd_vars["output"]), "gcd_top", with_fill_cells=True)
        return subprocess.CompletedProcess(["klayout"], 0, "", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", fake_batch)
    monkeypatch.setattr(step_io, "json_write", lambda *_a, **_kw: False)
    with pytest.raises(OSError, match="could not write"):
        run_step(workspace, step)


@pytest.mark.parametrize("option", ["timeout_s", "threads"])
def test_dummy_fill_rejects_invalid_options(tmp_path, option):
    workspace, step = _fill_workspace(tmp_path)
    workspace.parameters.data["dummy_fill"] = {option: 0}

    with pytest.raises(ValueError, match=f"option {option} must be a positive integer"):
        run_step(workspace, step)


def test_density_check_rejects_invalid_window_step_and_uses_top_module(tmp_path, monkeypatch):
    input_gds = tmp_path / "gcd.gds"
    input_gds.write_bytes(b"mock-gds")
    deck = tmp_path / "ics55_density.drc"
    deck.write_text("# deck\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd_top"),
        pdk=PDK(name="mock", klayout_density_deck=deck),
        parameters=Parameters(data={"density_check": {"window_step": -1}}),
        flow=Flow(data={"steps": []}),
    )
    step = build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.DENSITY_CHECK.value,
        input_def=None,
        input_verilog=None,
        input_gds=input_gds,
        step_directory=tmp_path / "26_density_check_klayout",
    )
    build_step_space(step)
    with pytest.raises(ValueError, match="option window_step must be a positive number"):
        run_step(workspace, step)

    workspace.parameters.data["density_check"] = {"window_step": 50.0}
    seen: dict[str, str] = {}

    def fake_batch(script, rd_vars, log_path, timeout_s=3600):
        seen.update(rd_vars)
        Path(rd_vars["report"]).write_text(
            _CLEAN_DENSITY_LYRDB.replace("top_chip", rd_vars["topcell"]), encoding="utf-8"
        )
        return subprocess.CompletedProcess(["klayout"], 0, "", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", fake_batch)
    assert run_step(workspace, step) is True
    assert seen["topcell"] == "gcd_top"
    assert step.feature.step is not None
    payload = json.loads(step.feature.step.read_text(encoding="utf-8"))
    assert payload["top_cell"] == "gcd_top"
    assert payload["window_step"] == 50.0
    assert payload["report_summary"] == "report/density_check_summary.rpt"
    assert "topcell" not in payload and "summary_report" not in payload
