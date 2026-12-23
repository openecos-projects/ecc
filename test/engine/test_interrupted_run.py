import json
from pathlib import Path

import pytest

from chipcompiler.data.flow.document import STEP_RESULTS_DIGEST_FIELD
from chipcompiler.data.step.results import STATE_FILE, persist_step_results, results_digest
from chipcompiler.engine.interrupted_run import recover_interrupted_run
from test.flow_fixture import current_flow_document, step_fields


def _flow(tmp_path: Path, info: dict | None) -> Path:
    workspace = tmp_path / "workspace"
    home = workspace / "home"
    home.mkdir(parents=True)
    (home / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "steps": [
                    {
                        "name": "synthesis",
                        "tool": "yosys",
                        "state": "Ongoing",
                        "info": info or {},
                        **step_fields("synthesis", "yosys"),
                    }
                ],
            }
        )
    )
    return workspace


def _interrupted_save(workspace: Path, *, starting: bool) -> tuple[Path, Path]:
    step = {"name": "synthesis", "tool": "yosys", **step_fields("synthesis", "yosys")}
    ongoing = {
        **step,
        "state": "Ongoing",
        "info": {"execution": {"schema_version": 1, "run_id": "run-1"}},
    }
    finished = {**step, "state": "Success"}
    raw, stored = (finished, ongoing) if starting else (ongoing, finished)
    flow = current_flow_document([raw])
    flow[STEP_RESULTS_DIGEST_FIELD] = results_digest([raw])
    path = workspace / "home/flow.json"
    path.parent.mkdir()
    path.write_text(json.dumps(flow))
    directory = workspace / step["directory"]
    directory.mkdir()
    persist_step_results(workspace, [stored])
    return path, directory / STATE_FILE


def test_finished_step_is_not_recovered_or_rewritten(tmp_path):
    paths = _interrupted_save(tmp_path, starting=False)
    before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
    assert recover_interrupted_run(tmp_path, run_id="run-1", allow_markerless=False) == ()
    assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths] == before
    assert json.loads(paths[1].read_text())["state"] == "Success"


def test_started_step_is_recovered_in_both_files(tmp_path):
    path, state_path = _interrupted_save(tmp_path, starting=True)
    assert recover_interrupted_run(tmp_path, run_id="run-1", allow_markerless=False) == (
        "synthesis",
    )
    flow = json.loads(path.read_text())
    step = flow["steps"][0]
    stored = json.loads(state_path.read_text())
    assert step["state"] == stored["state"] == "Incomplete"
    assert step["failure"] == stored["failure"]
    assert step["info"] == {} and "run_markers" not in stored
    assert flow[STEP_RESULTS_DIGEST_FIELD] == results_digest(flow["steps"])


def test_failed_ledger_write_restores_step_results(tmp_path, monkeypatch):
    path, state_path = _interrupted_save(tmp_path, starting=True)
    before = path.read_bytes(), state_path.read_bytes()

    def fail_write(*args):
        assert json.loads(state_path.read_text())["state"] == "Incomplete"
        return False

    monkeypatch.setattr("chipcompiler.engine.interrupted_run.json_write", fail_write)
    with pytest.raises(OSError, match="failed to save recovered flow state"):
        recover_interrupted_run(tmp_path, run_id="run-1", allow_markerless=False)
    assert (path.read_bytes(), state_path.read_bytes()) == before


def test_recovers_matching_transport_neutral_marker(tmp_path):
    workspace = _flow(
        tmp_path,
        {"execution": {"schema_version": 1, "run_id": "run-1", "started_at": 1.0}},
    )
    assert recover_interrupted_run(workspace, run_id="run-1", allow_markerless=False) == (
        "synthesis",
    )
    step = json.loads((workspace / "home" / "flow.json").read_text())["steps"][0]
    assert step["state"] == "Incomplete"
    assert "execution" not in step["info"]


def test_registered_recovery_does_not_touch_another_run(tmp_path):
    workspace = _flow(
        tmp_path,
        {"execution": {"schema_version": 1, "run_id": "run-2", "started_at": 1.0}},
    )
    assert recover_interrupted_run(workspace, run_id="run-1", allow_markerless=False) == ()
    step = json.loads((workspace / "home" / "flow.json").read_text())["steps"][0]
    assert step["state"] == "Ongoing"


def test_orphan_recovery_accepts_legacy_markerless_flow(tmp_path):
    workspace = _flow(tmp_path, None)
    assert recover_interrupted_run(workspace, run_id=None, allow_markerless=True) == ("synthesis",)
