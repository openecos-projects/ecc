"""The run event log records a run as one JSON object per line."""

import json
import threading
import time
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
    monkeypatch.setattr("chipcompiler.utility.version.build_identity", lambda: ("a" * 40, None))
    monkeypatch.setenv("ECC_THREADS", "7")
    monkeypatch.setenv("ECC_STEP_SUBPROCESS", "0")
    ledger = [
        {
            "name": "synthesis",
            "tool": "yosys",
            "state": "Success",
            "runtime": "0:0:8",
            "active_generation_id": "attempt-A",
        },
        {"name": "floorplan", "tool": "ecc", "state": "Incomplete", "failure": FAILURE},
    ]
    workspace = SimpleNamespace(
        directory=str(tmp_path), flow=SimpleNamespace(data={"steps": ledger})
    )
    synthesis = _step(tmp_path, "synthesis", "yosys")
    floorplan = _step(tmp_path, "floorplan", "ecc")
    log = RunEventLog(workspace, RUN_ID, max_parallel_steps=3)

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
                "build_commit": "a" * 40,
                "execution_budget": {
                    "threads": 7,
                    "explicit_threads": True,
                    "parallel_enabled": False,
                    "max_parallel_steps": 3,
                },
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
            "data": {
                "status": "success",
                "runtime": "0:0:8",
                "peak_memory_mb": None,
                "active_generation_id": "attempt-A",
            },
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
            "message": "run failed at floorplan (tool_error): ERROR: Module `top' not found!",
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


def test_a_finished_step_reports_its_metrics_parameters_and_tool_decisions(tmp_path):
    directory = tmp_path / "06_placement_dreamplace"
    (directory / "analysis").mkdir(parents=True)
    (directory / "analysis" / "qor_metrics.json").write_text(
        json.dumps(
            {
                "metrics": [
                    {"id": "instance_count", "value": 489, "unit": "count"},
                    {"id": "place_hpwl", "value": 4120.5, "unit": "um"},
                ]
            }
        ),
        encoding="utf-8",
    )
    density = {"param": "place.target_density", "value": 0.4, "default": 0.6, "source": "project"}
    (directory / "params.json").write_text(json.dumps({"parameters": [density]}), encoding="utf-8")
    log = directory / "placement.log"
    log.write_text(
        "[WARNING] target_density 0.4 is smaller than utilization 0.511338, ignored\n",
        encoding="utf-8",
    )
    placement = SimpleNamespace(
        name="placement",
        tool="dreamplace",
        directory=directory,
        analysis=SimpleNamespace(qor_metrics=directory / "analysis" / "qor_metrics.json"),
        log=SimpleNamespace(file=log),
    )
    notice = {
        "code": "place.target_density_ignored",
        "message": "place.target_density 0.4 is below the design utilization 0.511, so "
        "DreamPlace placed at 0.511 instead; set place.target_density to at least 0.511 "
        "to choose the density.",
    }
    ledger = [
        {
            "name": "placement",
            "tool": "dreamplace",
            "state": "Success",
            "runtime": "0:1:1",
            "notices": [notice],
        }
    ]
    workspace = SimpleNamespace(
        directory=str(tmp_path), flow=SimpleNamespace(data={"steps": ledger})
    )

    RunEventLog(workspace, RUN_ID).on_step_completed(placement, StateEnum.Success)

    events = [(e["event"], e["level"], e["message"], e.get("data")) for e in _events(tmp_path)]
    assert events[1:] == [
        (
            "step.metrics",
            "info",
            "placement (dreamplace): place_hpwl 4120.5 um",
            {
                "metrics": [
                    {"id": "instance_count", "value": 489, "unit": "count"},
                    {"id": "place_hpwl", "value": 4120.5, "unit": "um"},
                ]
            },
        ),
        (
            "step.parameters",
            "info",
            "placement (dreamplace) used place.target_density=0.4 (project)",
            {"parameters": [density]},
        ),
        (
            "step.notice",
            "warning",
            "placement (dreamplace): place.target_density 0.4 is below the design utilization "
            "0.511, so DreamPlace placed at 0.511 instead; set place.target_density to at "
            "least 0.511 to choose the density.",
            {"code": "place.target_density_ignored"},
        ),
    ]


def test_a_running_step_reports_its_progress(tmp_path, monkeypatch):
    monkeypatch.setattr("chipcompiler.engine.events.PROGRESS_INTERVAL", 0.01)
    log = tmp_path / "placement.log"
    placement = SimpleNamespace(name="placement", tool="dreamplace", log=SimpleNamespace(file=log))
    workspace = SimpleNamespace(directory=str(tmp_path), flow=SimpleNamespace(data={"steps": []}))
    events = RunEventLog(workspace, RUN_ID)

    events.on_execution_started("run", ("placement",))
    events.on_step_started(placement)
    log.write_text(
        "[INFO   ] Using Torch CPU device\n"
        "[INFO   ] iteration  600, (  12,  3,  0), Obj 3.9E+02, HPWL 2.0E+06, Overflow 1.2E-01\n"
        "[INFO   ] full step 10.878 ms\n",
        encoding="utf-8",
    )
    path = events_path(tmp_path, RUN_ID)
    deadline = time.monotonic() + 10
    while '"iteration": 600' not in path.read_text(encoding="utf-8"):
        assert time.monotonic() < deadline, "no progress event"
        time.sleep(0.01)
    events.on_execution_finished(StateEnum.Success.value, None)

    progress = next(e for e in reversed(_events(tmp_path)) if e["event"] == "step.progress")
    assert progress["message"].startswith("placement (dreamplace) running 0:00:")
    assert progress["message"].endswith(": iteration 600, overflow 0.12")
    assert {key: progress["data"][key] for key in ("iteration", "hpwl", "overflow")} == {
        "iteration": 600,
        "hpwl": 2000000.0,
        "overflow": 0.12,
    }


def test_implicit_affinity_and_unknown_checkout_never_use_workspace_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("ECC_THREADS", raising=False)
    monkeypatch.delenv("ECC_STEP_SUBPROCESS", raising=False)
    monkeypatch.setattr("chipcompiler.utility.threads._available_cpus", lambda: 5)
    monkeypatch.setattr("chipcompiler.utility.version.build_identity", lambda: (None, None))
    monkeypatch.setattr("chipcompiler.utility.version._source_commit", lambda: None)
    workspace = SimpleNamespace(
        directory=tmp_path,
        flow=SimpleNamespace(data={"steps": [], "build_commit": "f" * 40}),
    )
    log = RunEventLog(workspace, RUN_ID)
    log.on_execution_started("run", ())
    log.on_execution_finished(StateEnum.Success.value, None)
    started = _events(tmp_path)[0]["data"]
    assert "build_commit" not in started
    assert "tools" not in started
    assert started["execution_budget"] == {
        "threads": 5,
        "explicit_threads": False,
        "parallel_enabled": True,
    }
