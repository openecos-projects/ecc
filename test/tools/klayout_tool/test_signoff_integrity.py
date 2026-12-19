import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import klayout.db as db
import pytest

from chipcompiler.diagnostics.model import StepDiagnosticError
from chipcompiler.tools import klayout_tool
from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items
from chipcompiler.tools.klayout_tool import chip_finish, cli, rule_check, step_io
from chipcompiler.tools.klayout_tool.adapter import KLayoutToolAdapter
from chipcompiler.tools.klayout_tool.lyrdb import parse_lyrdb
from chipcompiler.tools.protocol import (
    active_attempt_id,
    active_managed_runner,
    active_upstream_generations,
    child_termination_collector,
)
from chipcompiler.tools.registry import get_tool_manifest
from test.tools.klayout_tool.test_chip_finish import _io_chip_workspace, _write_mock_sealring_script
from test.tools.klayout_tool.test_rule_check import _drc_step, _fake_batch


@pytest.mark.parametrize("mode", ["absolute", "traversal", "symlink"])
def test_checklist_requires_confined_paths(tmp_path, mode):
    workspace, step, _ = _drc_step(tmp_path)
    files = step_io.step_files(step)
    external = tmp_path / "report/out.lyrdb"
    external.parent.mkdir()
    external.write_text("external")
    if mode == "symlink":
        (files.report_dir / "out.lyrdb").symlink_to(external)
    raw = {
        "absolute": str(external),
        "traversal": "../report/out.lyrdb",
        "symlink": "report/out.lyrdb",
    }[mode]
    files.feature_json.write_text(
        json.dumps({"report_lyrdb": raw, "clean": True, "total_violations": 0})
    )
    assert [item["state"] for item in post_harden_step_checklist_items(workspace, step)] == [
        "failed",
        "unavailable",
    ]


def test_checklist_rejects_escaping_summary_even_with_valid_database(tmp_path):
    workspace, step, _ = _drc_step(tmp_path)
    files = step_io.step_files(step)
    (files.report_dir / "out.lyrdb").write_text("<report-database><items/></report-database>")
    files.feature_json.write_text(
        json.dumps(
            {
                "report_lyrdb": "report/out.lyrdb",
                "report_summary": "../report/out.rpt",
                "clean": True,
                "total_violations": 0,
            }
        )
    )
    assert all(item["blocked"] for item in post_harden_step_checklist_items(workspace, step))


@pytest.mark.parametrize(
    "body",
    [
        "",
        "<top-cell>other</top-cell><items/>",
        "<top-cell>top</top-cell><top-cell>other</top-cell><items/>",
    ],
)
def test_incomplete_or_wrong_top_database_cannot_publish_clean_summary(tmp_path, monkeypatch, body):
    workspace, step, deck = _drc_step(tmp_path)
    _fake_batch(monkeypatch, lyrdb=f"<report-database>{body}</report-database>")
    with pytest.raises(ValueError, match="items|top-cell"):
        rule_check.run_rule_check(workspace, step, title="DRC", deck=deck, rd_vars={}, timeout_s=5)
    assert not step_io.step_files(step).feature_json.exists()


def test_empty_items_with_fallback_cell_name_is_clean(tmp_path):
    path = tmp_path / "report.lyrdb"
    path.write_text(
        "<report-database><cells><cell><name>child</name></cell></cells><items/></report-database>"
    )
    report = parse_lyrdb(path, expected_top="top")
    assert (report.total_violations, report.cell_name) == (0, "child")


def test_chip_finish_alias_rejected_before_discard(tmp_path):
    workspace, step = _io_chip_workspace(
        tmp_path, _write_mock_sealring_script(tmp_path / "seal.py")
    )
    source = step_io.input_gds(step)
    before = source.read_bytes()
    files = step_io.step_files(step)
    files.output_gds.symlink_to(source)
    with pytest.raises(ValueError, match="must differ"):
        chip_finish.run_chip_finish(workspace, step)
    assert files.output_gds.is_symlink() and source.read_bytes() == before


def test_chip_finish_reopens_finished_layout_before_publishing(tmp_path, monkeypatch):
    workspace, step = _io_chip_workspace(
        tmp_path, _write_mock_sealring_script(tmp_path / "seal.py")
    )

    def wrong_output(*, output_gds, **_):
        layout = db.Layout()
        layout.create_cell("wrong")
        layout.write(str(output_gds))

    monkeypatch.setattr(chip_finish, "_run_sealring_script", wrong_output)
    with pytest.raises(ValueError, match="top cell"):
        chip_finish.run_chip_finish(workspace, step)
    files = step_io.step_files(step)
    assert not files.feature_json.exists() and not files.output_gds.exists()


def test_registered_capabilities_are_used_by_the_prepared_steps(tmp_path):
    manifest = get_tool_manifest("klayout")
    assert manifest is not None
    adapter = KLayoutToolAdapter(manifest)
    expected = {
        "gds_preview": "layout.render@1",
        "chip_finish": "layout.chip_finish@1",
        "dummy_fill": "layout.dummy_fill@1",
        "gds_drc": "verification.gds_drc@1",
        "density_check": "verification.density@1",
        "gds_antenna": "verification.gds_antenna@1",
        "gds_lvs": "verification.gds_lvs@1",
    }
    assert set(expected.values()) <= set(manifest.capabilities)
    for name, capability in expected.items():
        prepared = adapter.prepare(
            {
                "step_id": name,
                "attempt_id": "current",
                "staging_dir": tmp_path,
                "argv": ["klayout"],
            },
            {},
        )
        (spec,) = prepared.invocation_specs
        assert (prepared.step_id, prepared.capability) == (name, capability)
        assert (spec.step_id, spec.capability) == (name, capability)


def test_workspace_adapter_forwards_the_actual_step_to_batch(tmp_path, monkeypatch):
    manifest = get_tool_manifest("klayout")
    assert manifest is not None
    workspace, step, deck = _drc_step(tmp_path)
    monkeypatch.setattr(cli, "resolve_klayout_bin", lambda: Path("/klayout"))

    def run(**_):
        return cli.run_klayout_batch(deck, {}, tmp_path / "batch.log").returncode == 0

    monkeypatch.setattr(klayout_tool, "run_step", run)
    managed = Mock()
    managed.invoke.return_value = SimpleNamespace(
        raw_returncode=0,
        signal_number=None,
        timed_out=False,
        stdout_log_path=tmp_path / "out",
        stderr_log_path=tmp_path / "err",
        tool_result_status="not_expected",
        termination_record={},
    )
    with active_attempt_id("current"):
        report = KLayoutToolAdapter(manifest).run_workspace_step(
            workspace=workspace, step=step, runner=managed
        )
    spec = managed.invoke.call_args.args[0]
    assert spec.step_id == report.step_id == "gds_drc"
    assert spec.capability == "verification.gds_drc@1"
    assert report.status == "ok"


@pytest.mark.parametrize(
    "state,reason,code",
    [
        ("effective", "user_cancel", "operation.cancelled"),
        ("sent", "worker_shutdown", "worker.interrupted"),
        ("blocked_remaining_steps", "host_protection", "resource.host_protection"),
    ],
)
def test_batch_records_stop_before_logs_and_binds_step(tmp_path, monkeypatch, state, reason, code):
    script = tmp_path / "deck"
    script.touch()
    monkeypatch.setattr(cli, "resolve_klayout_bin", lambda: Path("/klayout"))
    event = {
        "event_id": "stop",
        "reason": reason,
        "dispatch_state": state,
        "accepted_seq": 1,
    }
    effective = "stop" if state == "effective" else None
    managed = Mock()
    managed.invoke.return_value = SimpleNamespace(
        raw_returncode=-15 if state == "sent" else 0,
        signal_number=None,
        timed_out=False,
        stdout_log_path=tmp_path / "out",
        stderr_log_path=tmp_path / "err",
        tool_result_status="not_expected",
        termination_record={"stop_events": [event], "effective_stop_event_id": effective},
    )
    with (
        cli.active_klayout_step("gds_lvs"),
        active_managed_runner(managed),
        active_attempt_id("attempt"),
        active_upstream_generations({"harden": "abc"}),
        child_termination_collector() as terms,
    ):

        def read_log(path):
            assert terms[0].get("effective_stop_event_id") == effective
            assert terms[0]["stop_events"] == [event]
            return ""

        monkeypatch.setattr(cli, "_log_text", read_log)
        monkeypatch.setattr(cli, "_save_log", Mock(side_effect=OSError("unwritable log")))
        with pytest.raises(StepDiagnosticError, match=reason) as caught:
            cli.run_klayout_batch(script, {}, tmp_path / "klayout.log")
    assert caught.value.error.code == code
    spec = managed.invoke.call_args.args[0]
    assert (spec.step_id, spec.capability, spec.upstream_generation_ids) == (
        "gds_lvs",
        "verification.gds_lvs@1",
        {"harden": "abc"},
    )
