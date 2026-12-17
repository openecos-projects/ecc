"""The shared KLayout step helpers and the rule-deck check runner."""

import json
import subprocess
from pathlib import Path

import pytest

from chipcompiler.data import OriginDesign, SkippableStepEnum, Workspace
from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items
from chipcompiler.tools.klayout_tool import rule_check, step_io
from chipcompiler.tools.klayout_tool.builder import build_step

_DIRTY_LYRDB = """<?xml version="1.0" encoding="utf-8"?>
<report-database>
  <top-cell>gcd_top</top-cell>
  <items>
    <item><category>'M1.S.1'</category><cell>gcd_top</cell><values/></item>
    <item><category>'M1.S.1'</category><cell>gcd_top</cell><values/></item>
    <item><category>M1.W.1</category><cell>gcd_top</cell><values/></item>
  </items>
</report-database>
"""


def _drc_step(tmp_path: Path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd_top"))
    gds = tmp_path / "in.gds"
    gds.write_bytes(b"gds")
    step = build_step(
        workspace,
        SkippableStepEnum.GDS_DRC.value,
        None,
        None,
        step_directory=tmp_path / "gds_drc_klayout",
        input_gds=gds,
    )
    deck = tmp_path / "drc.lydrc"
    deck.write_text("# deck\n")
    return workspace, step, deck


def _fake_batch(monkeypatch, *, lyrdb: str | None, returncode: int = 0) -> list[dict]:
    calls: list[dict] = []

    def run(script, rd_vars, log_path, timeout_s):
        calls.append(dict(rd_vars))
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("log\n")
        if lyrdb is not None:
            Path(rd_vars["report"]).write_text(lyrdb)
        return subprocess.CompletedProcess([str(script)], returncode, "", "")

    monkeypatch.setattr(step_io, "run_klayout_batch", run)
    return calls


def test_rule_check_publishes_one_schema_on_the_top_module(tmp_path, monkeypatch):
    workspace, step, deck = _drc_step(tmp_path)
    calls = _fake_batch(monkeypatch, lyrdb=_DIRTY_LYRDB)

    report = rule_check.run_rule_check(
        workspace, step, title="DRC", deck=deck, rd_vars={"feol": "true"}, timeout_s=5
    )

    assert report.total_violations == 3
    assert calls[0]["topcell"] == "gcd_top"
    assert calls[0]["feol"] == "true"
    summary = json.loads(step_io.step_files(step).feature_json.read_text())
    assert summary["top_cell"] == "gcd_top"
    assert summary["tool"] == "klayout"
    assert summary["report_lyrdb"] == "report/gcd_gds_drc.lyrdb"
    assert summary["report_summary"] == "report/gds_drc_summary.rpt"
    assert summary["violations_by_rule"] == {"M1.S.1": 2, "M1.W.1": 1}
    assert summary["clean"] is False
    gate = post_harden_step_checklist_items(workspace, step)[0]
    assert gate["state"] == "failed"


def test_rule_check_failure_leaves_no_earlier_outputs(tmp_path, monkeypatch):
    workspace, step, deck = _drc_step(tmp_path)
    _fake_batch(monkeypatch, lyrdb=_DIRTY_LYRDB)
    rule_check.run_rule_check(workspace, step, title="DRC", deck=deck, rd_vars={}, timeout_s=5)
    files = step_io.step_files(step)
    _fake_batch(monkeypatch, lyrdb=None, returncode=1)

    with pytest.raises(RuntimeError, match="exited with status 1"):
        rule_check.run_rule_check(workspace, step, title="DRC", deck=deck, rd_vars={}, timeout_s=5)

    assert not files.feature_json.exists()
    assert not (files.report_dir / "gcd_gds_drc.lyrdb").exists()
    assert not (files.report_dir / "gds_drc_summary.rpt").exists()


def test_rule_check_timeout_is_a_failure(tmp_path, monkeypatch):
    workspace, step, deck = _drc_step(tmp_path)

    def time_out(script, rd_vars, log_path, timeout_s):
        raise subprocess.TimeoutExpired(str(script), timeout_s)

    monkeypatch.setattr(step_io, "run_klayout_batch", time_out)
    with pytest.raises(RuntimeError, match="timed out after 5 s"):
        rule_check.run_rule_check(workspace, step, title="DRC", deck=deck, rd_vars={}, timeout_s=5)


def test_an_unwritten_step_summary_is_a_failure(tmp_path, monkeypatch):
    workspace, step, deck = _drc_step(tmp_path)
    _fake_batch(monkeypatch, lyrdb=_DIRTY_LYRDB)
    monkeypatch.setattr(step_io, "json_write", lambda *args, **kwargs: False)

    with pytest.raises(OSError, match="could not write"):
        rule_check.run_rule_check(workspace, step, title="DRC", deck=deck, rd_vars={}, timeout_s=5)


def test_top_cell_falls_back_to_the_design_name():
    assert (
        step_io.top_cell(Workspace(directory=Path("."), design=OriginDesign(name="gcd"))) == "gcd"
    )
    with pytest.raises(ValueError, match="neither a top module nor a name"):
        step_io.top_cell(Workspace(directory=Path("."), design=OriginDesign(name="")))


@pytest.mark.parametrize(
    ("reader", "value"),
    [
        (lambda options: step_io.bool_option(options, "x", default=True), "maybe"),
        (lambda options: step_io.bool_option(options, "x", default=True), 1),
        (lambda options: step_io.positive_int_option(options, "x", default=1), "abc"),
        (lambda options: step_io.positive_int_option(options, "x", default=1), 0),
        (lambda options: step_io.positive_int_option(options, "x", default=1), True),
        (lambda options: step_io.positive_float_option(options, "x", default=1.0), -0.5),
    ],
)
def test_invalid_step_options_fail_closed(reader, value):
    with pytest.raises(ValueError, match="option x must be"):
        reader({"x": value})


def test_step_options_read_the_registered_step_table(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.parameters.data = {"gds_drc": {"feol": False}}
    options = step_io.step_options(workspace, "gds_drc")
    assert step_io.bool_option(options, "feol", default=True) is False
    assert step_io.positive_int_option(options, "timeout_s", default=3600) == 3600
    workspace.parameters.data = {"gds_drc": "feol"}
    with pytest.raises(ValueError, match="must be a table"):
        step_io.step_options(workspace, "gds_drc")
