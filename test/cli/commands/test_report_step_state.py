"""Step reports must not reuse stale STA results or an interrupted run's checklist."""

import pytest

from test.cli.commands.test_report_step import _write, run_step, step_args
from test.flow_fixture import current_flow_document


def _sta_workspace(tmp_path, state):
    ws = tmp_path / "ws"
    step = ws / "sta_ecc"
    record = {"name": "sta", "tool": "ecc", "state": state}
    _write(ws / "home/flow.json", current_flow_document([record]))
    _write(step / "feature/sta.step.json", {"run": {"state": "Success"}})
    _write(step / "feature/sta.db.json", {"cells": 42})
    _write(step / "analysis/qor_metrics.json", {"metrics": [{"id": "setup_wns", "value": -1}]})
    _write(step / "analysis/qor_summary.json", {"metric_count": 1, "quality_status": "blocked"})
    _write(
        step / "checklist.json",
        {"status": "blocked", "summary": {"blocked": 1}, "checklist": [{"step": "sta"}]},
    )
    return step


@pytest.mark.parametrize("state", ["Unstart", "Pending", "Ongoing", "Skipped"])
def test_sta_without_current_results_hides_existing_files(tmp_path, capsys, plain_records, state):
    _sta_workspace(tmp_path, state)
    rc, (_, overview) = run_step(step_args(tmp_path, "--plain"), capsys, plain_records)
    assert rc == 0
    assert overview["status"] == state.lower()
    assert overview["blocked"] == "0"
    assert not {"metrics", "quality", "checklist"}.intersection(overview)

    rc, (head, *sections) = run_step(step_args(tmp_path, "sta", "--plain"), capsys, plain_records)
    assert rc == 0
    assert head["status"] == state.lower()
    assert sections == [
        {"step": "sta", "section": section, "section_status": "unavailable"}
        for section in ("feature", "analysis", "checklist")
    ]


@pytest.mark.parametrize("state", ["Incomplete", "Invalid"])
def test_failed_sta_only_shows_its_own_diagnostics(tmp_path, capsys, plain_records, state):
    step = _sta_workspace(tmp_path, state)
    _write(step.parent / "home/checklist.json", {"checklist": [{"step": "sta", "state": "pass"}]})
    args = step_args(tmp_path, "sta", "--plain")
    rc, records = run_step(args, capsys, plain_records)
    assert rc == 0
    assert {r["section"] for r in records if "kind" in r} == {"feature", "analysis", "checklist"}
    assert any(r.get("source") == "step" and r["blocked"] == "1" for r in records)

    (step / "checklist.json").unlink()
    rc, records = run_step(args, capsys, plain_records)
    assert rc == 0
    assert [r for r in records if r.get("section") == "checklist"] == [
        {"step": "sta", "section": "checklist", "section_status": "unavailable"}
    ]


def test_recovered_sta_cannot_reuse_home_checklist_from_success(tmp_path, capsys, plain_records):
    from chipcompiler.engine.interrupted_run import recover_interrupted_run

    step = _sta_workspace(tmp_path, "Success")
    ws = step.parent
    (step / "checklist.json").unlink()
    _write(ws / "home/checklist.json", {"checklist": [{"step": "sta", "state": "pass"}]})
    args = step_args(tmp_path, "sta", "--section", "checklist", "--plain")
    rc, (_, summary, _) = run_step(args, capsys, plain_records)
    assert rc == 0 and summary["source"] == "home"

    record = {"name": "sta", "tool": "ecc", "state": "Ongoing"}
    _write(ws / "home/flow.json", current_flow_document([record]))
    assert recover_interrupted_run(ws, run_id=None, allow_markerless=True) == ("sta",)
    rc, (head, section) = run_step(args, capsys, plain_records)
    assert rc == 0 and head["status"] == "incomplete"
    assert section == {"step": "sta", "section": "checklist", "section_status": "unavailable"}
