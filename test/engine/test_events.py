"""The run event log records a run as one JSON object per line."""

import json
import threading
from types import SimpleNamespace

from chipcompiler import __version__
from chipcompiler.data import StateEnum
from chipcompiler.engine.events import RunEventLog, events_path

RUN_ID = "9f854bfc-7154-4701-ac23-c36a69397b16"
FAILURE = {
    "kind": "tool_error",
    "summary": "ERROR: Module `top' not found!",
    "message": "synthesis(yosys) worker reported failure",
    "log": "01_synthesis_yosys/log/synthesis.log",
}


def _step(tmp_path, name, tool):
    return SimpleNamespace(
        name=name, tool=tool, log=SimpleNamespace(file=str(tmp_path / f"{name}.log"))
    )


def _events(tmp_path):
    lines = events_path(tmp_path, RUN_ID).read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in lines]
    for event in events:
        assert event.pop("time")
        assert event.pop("schema_version") == 1
        assert event.pop("run_id") == RUN_ID
    return events


def test_a_failed_run_is_recorded_step_by_step(tmp_path, monkeypatch):
    monkeypatch.setattr("os.getpid", lambda: 42)
    ledger = [
        {"name": "synthesis", "tool": "yosys", "state": "Success", "runtime": "0:0:8"},
        {"name": "floorplan", "tool": "ecc", "state": "Incomplete", "failure": FAILURE},
    ]
    workspace = SimpleNamespace(
        directory=str(tmp_path), flow=SimpleNamespace(data={"steps": ledger})
    )
    synthesis = _step(tmp_path, "synthesis", "yosys")
    floorplan = _step(tmp_path, "floorplan", "ecc")
    log = RunEventLog(workspace, RUN_ID)

    log.on_execution_started("run", ())
    log.on_step_started(synthesis)
    log.on_subflow_stage(synthesis, {"name": "run synthesis", "state": "Ongoing"})
    log.on_subflow_stage(
        synthesis, {"name": "run synthesis", "state": "Success", "runtime": "0:0:7"}
    )
    log.on_step_completed(synthesis, StateEnum.Success)
    log.on_step_started(floorplan)
    log.on_step_completed(floorplan, StateEnum.Imcomplete, "worker reported failure")
    log.on_execution_finished(StateEnum.Imcomplete.value, None)

    assert _events(tmp_path) == [
        {
            "seq": 1,
            "event": "run.started",
            "level": "info",
            "message": "run started, 2 steps: synthesis -> floorplan",
            "data": {
                "intent": "run",
                "steps": ["synthesis", "floorplan"],
                "ecc_version": __version__,
                "pid": 42,
            },
        },
        {
            "seq": 2,
            "event": "step.started",
            "level": "info",
            "step": "synthesis",
            "tool": "yosys",
            "message": "synthesis (yosys) started",
            "data": {"log": "synthesis.log"},
        },
        {
            "seq": 3,
            "event": "stage.updated",
            "level": "info",
            "step": "synthesis",
            "tool": "yosys",
            "message": "synthesis (yosys): run synthesis ongoing",
            "data": {"name": "run synthesis", "state": "Ongoing"},
        },
        {
            "seq": 4,
            "event": "stage.updated",
            "level": "info",
            "step": "synthesis",
            "tool": "yosys",
            "message": "synthesis (yosys): run synthesis success 0:0:7",
            "data": {"name": "run synthesis", "state": "Success", "runtime": "0:0:7"},
        },
        {
            "seq": 5,
            "event": "step.finished",
            "level": "info",
            "step": "synthesis",
            "tool": "yosys",
            "message": "synthesis (yosys) success in 0:0:8",
            "data": {"status": "success", "runtime": "0:0:8", "peak_memory_mb": None},
        },
        {
            "seq": 6,
            "event": "step.started",
            "level": "info",
            "step": "floorplan",
            "tool": "ecc",
            "message": "floorplan (ecc) started",
            "data": {"log": "floorplan.log"},
        },
        {
            "seq": 7,
            "event": "step.finished",
            "level": "error",
            "step": "floorplan",
            "tool": "ecc",
            "message": "floorplan (ecc) failed (tool_error): ERROR: Module `top' not found!",
            "data": {
                "status": "incomplete",
                "runtime": None,
                "peak_memory_mb": None,
                "failure": FAILURE,
            },
        },
        {
            "seq": 8,
            "event": "run.finished",
            "level": "error",
            "message": "run failed at floorplan",
            "data": {
                "status": "failed",
                "executed_steps": ["synthesis"],
                "failed_steps": ["floorplan"],
            },
        },
    ]


def test_a_cancelled_run_says_so(tmp_path):
    cancel = threading.Event()
    cancel.set()
    workspace = SimpleNamespace(
        directory=str(tmp_path), flow=SimpleNamespace(data={"steps": []}), _ecc_cancel_event=cancel
    )
    log = RunEventLog(workspace, RUN_ID)

    # The cancel stopped the running step, so the flow ends Incomplete.
    log.on_execution_finished(StateEnum.Imcomplete.value, None)

    assert _events(tmp_path) == [
        {
            "seq": 1,
            "event": "run.finished",
            "level": "error",
            "message": "run cancelled",
            "data": {"status": "cancelled", "executed_steps": [], "failed_steps": []},
        }
    ]


def test_an_unwritable_log_does_not_stop_the_run(tmp_path, caplog):
    (tmp_path / "log").write_text("a file where the log directory should be", encoding="utf-8")
    workspace = SimpleNamespace(directory=str(tmp_path), flow=SimpleNamespace(data={"steps": []}))
    log = RunEventLog(workspace, RUN_ID)

    log.on_execution_started("run", ("synthesis",))
    log.on_execution_finished(StateEnum.Success.value, None)

    assert [record.getMessage() for record in caplog.records] == [
        f"cannot write the run event log {events_path(tmp_path, RUN_ID)}"
    ]
