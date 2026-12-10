import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.engine import resource_observation as resources
from chipcompiler.engine.resource_observation import ResourceObservation, start_observation
from test.flow_fixture import step_fields


def _process(root, pid, parent=0, *, start="100", pages=10, children=""):
    directory = root / str(pid)
    directory.mkdir(exist_ok=True)
    fields = ["S", str(parent)] + ["0"] * 17 + [start, "0", str(pages)]
    (directory / "stat").write_text(f"{pid} (example (worker)) " + " ".join(fields))
    task = directory / "task" / str(pid)
    task.mkdir(parents=True, exist_ok=True)
    (task / "children").write_text(children)


def _observer(root, monkeypatch, *, isolated=True):
    monkeypatch.setattr(resources, "_PROC", root)
    observation = ResourceObservation(
        100, attempt_id="test-attempt", isolated=isolated, step="placement", tool="ecc"
    )
    observation.start_id = "100"
    return observation


def test_rss_is_absolute_and_includes_children_of_all_threads(tmp_path, monkeypatch):
    _process(tmp_path, 100, pages=10, children="101")
    _process(tmp_path, 101, parent=100, pages=20)
    _process(tmp_path, 102, parent=100, pages=30)
    extra_thread = tmp_path / "100/task/999"
    extra_thread.mkdir()
    (extra_thread / "children").write_text("102 101")
    observation = _observer(tmp_path, monkeypatch)

    observation.sample()
    result = observation.finish()

    assert result["peak_rss_bytes"] == 60 * os.sysconf("SC_PAGE_SIZE")
    assert result["status"] == "available"
    assert result["sample_count"] == 1
    assert result["scope"] == "isolated_worker_process_tree"
    assert result["elapsed_seconds"] >= 0


def test_reused_root_pid_does_not_add_a_sample(tmp_path, monkeypatch):
    _process(tmp_path, 100, start="200")
    observation = _observer(tmp_path, monkeypatch)

    observation.sample()
    result = observation.finish()

    assert (result["status"], result["peak_rss_bytes"], result["sample_count"]) == (
        "unavailable",
        None,
        0,
    )
    assert result["reason"] == "Root PID identity changed"


def test_reparented_or_disappeared_children_are_partial(tmp_path, monkeypatch):
    _process(tmp_path, 100, children="101 102")
    _process(tmp_path, 101, parent=999)
    observation = _observer(tmp_path, monkeypatch)

    observation.sample()
    result = observation.finish()

    assert result["status"] == "partial"
    assert result["missed_processes"] == 2
    assert result["peak_rss_bytes"] == 10 * os.sysconf("SC_PAGE_SIZE")


def test_shared_process_scope_never_claims_step_attribution(tmp_path, monkeypatch):
    _process(tmp_path, 100)
    observation = _observer(tmp_path, monkeypatch, isolated=False)

    observation.sample()
    result = observation.finish()

    assert (result["scope"], result["status"]) == ("shared_process_tree", "partial")
    assert "Shared" in result["reason"]


def test_unavailable_proc_is_not_reported_as_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(resources, "_PROC", tmp_path)
    observation = start_observation(
        100, attempt_id="test-attempt", isolated=True, step="routing", tool="ecc"
    )

    result = observation.finish()

    assert (result["status"], result["peak_rss_bytes"], result["process_start_id"]) == (
        "unavailable",
        None,
        None,
    )


def test_sampling_errors_do_not_escape(monkeypatch):
    def denied(_pid):
        raise PermissionError("denied")

    monkeypatch.setattr(resources, "_stat", denied)
    observation = start_observation(
        100, attempt_id="test-attempt", isolated=True, step="sta", tool="ecc"
    )

    assert observation.finish()["status"] == "unavailable"


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="Linux proc required")
def test_real_worker_tree_is_sampled_and_sampler_stops(tmp_path):
    ready = tmp_path / "ready"
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import pathlib,subprocess,sys,time; "
            "child=subprocess.Popen([sys.executable,'-c',"
            "'import time; memory=bytearray(16000000); time.sleep(20)']); "
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid)); time.sleep(20)",
            str(ready),
        ],
        start_new_session=True,
    )
    observation = None
    try:
        deadline = time.monotonic() + 5
        while not ready.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.is_file()
        observation = start_observation(
            process.pid, attempt_id="test-attempt", isolated=True, step="routing", tool="ecc"
        )
        assert observation is not None
        time.sleep(0.3)
        result = observation.finish()
        assert result["status"] in {"available", "partial"}
        assert result["peak_rss_bytes"] > 16_000_000
        assert result["sample_count"] >= 1
        assert observation.thread is not None
        assert not observation.thread.is_alive()
    finally:
        if observation is not None:
            observation.finish()
        os.killpg(process.pid, 9)
        process.wait()


def test_frozen_execution_is_explicitly_shared(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    observation = start_observation(
        os.getpid(), attempt_id="test-attempt", isolated=False, step="placement", tool="ecc"
    )

    result = observation.finish()

    assert result["frozen"] is True
    assert result["scope"] == "shared_process_tree"


def test_failed_execution_persists_facts_and_rerun_gets_a_new_identity(monkeypatch, tmp_path):
    from chipcompiler.data import EccStep, StateEnum, Workspace
    from chipcompiler.engine.flow.runner import EngineFlow

    monkeypatch.setattr("chipcompiler.tools.run_step", lambda **_kwargs: False)
    workspace = Workspace(directory=tmp_path)
    workspace.flow.path = tmp_path / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "state": "Unstart",
                **step_fields("routing", "ecc"),
            }
        ],
    }
    assert workspace.flow.path is not None
    workspace.flow.path.write_text(json.dumps(workspace.flow.data))
    (tmp_path / "home").mkdir()
    flow = EngineFlow(workspace)
    step = EccStep(name="routing", directory=tmp_path, tool="ecc")
    flow.workspace_steps = [step]
    vars(flow)["engine_db"] = SimpleNamespace(engine=None)

    flow.run_step(step)
    first = json.loads(workspace.flow.path.read_text())["steps"][0]
    flow.run_step(step, rerun=True)
    second = json.loads(workspace.flow.path.read_text())["steps"][0]

    assert (
        first["resource_observation"]["attempt_id"] != second["resource_observation"]["attempt_id"]
    )
    assert second["state"] == StateEnum.Imcomplete.value
    flow.clear_states()
    assert "resource_observation" not in json.loads(workspace.flow.path.read_text())["steps"][0]


def test_skipping_a_successful_step_does_not_create_a_new_measurement(monkeypatch, tmp_path):
    from chipcompiler.data import EccStep, Workspace
    from chipcompiler.engine.flow.runner import EngineFlow

    workspace = Workspace(directory=tmp_path)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "state": "Success",
                "resource_observation": {"attempt_id": "previous-execution"},
                **step_fields("routing", "ecc"),
            }
        ],
    }
    workspace.flow.path = tmp_path / "flow.json"
    assert workspace.flow.path is not None
    workspace.flow.path.write_text(json.dumps(workspace.flow.data))
    (tmp_path / "home").mkdir()
    flow = EngineFlow(workspace)
    step = EccStep(name="routing", directory=tmp_path, tool="ecc")
    flow.workspace_steps = [step]
    monkeypatch.setattr(
        "chipcompiler.engine.flow.runner.execute_tool_step",
        lambda *_args, **_kwargs: pytest.fail("Skipped step ran"),
    )

    flow.run_step(step)

    assert workspace.flow.data.get("steps", [])[0].get("resource_observation") == {
        "attempt_id": "previous-execution"
    }


def test_start_commit_failure_preserves_previous_resource_facts(monkeypatch, tmp_path):
    from chipcompiler.data import EccStep, Workspace
    from chipcompiler.engine.flow.runner import EngineFlow

    workspace = Workspace(directory=tmp_path)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "state": "Unstart",
                "info": {},
                "resource_observation": {"attempt_id": "previous-execution"},
                **step_fields("routing", "ecc"),
            }
        ],
    }
    workspace.flow.path = tmp_path / "flow.json"
    assert workspace.flow.path is not None
    workspace.flow.path.write_text(json.dumps(workspace.flow.data))
    (tmp_path / "home").mkdir()
    flow = EngineFlow(workspace)
    step = EccStep(name="routing", directory=tmp_path, tool="ecc")
    flow.workspace_steps = [step]
    before = json.loads(json.dumps(workspace.flow.data))
    monkeypatch.setattr(flow, "save", lambda: False)
    observer = SimpleNamespace(runtime_operation={"operation_id": "new-operation"})

    with pytest.raises(RuntimeError, match="failed to persist runtime operation marker"):
        flow.run_step(step, rerun=True, observer=observer)

    assert workspace.flow.data == before


@pytest.mark.parametrize("shared_group", [True, False])
def test_cgroup_pressure_after_worker_exits(tmp_path, monkeypatch, shared_group):
    _process(tmp_path, 100)
    root = tmp_path / "cgroups"
    monkeypatch.setattr(resources, "_CGROUP", root)
    group = root / "worker"
    group.mkdir(parents=True)
    membership = tmp_path / "100/cgroup"
    membership.write_text("0::/worker\n")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemAvailable: 4096 kB\n")
    events = group / "memory.events"
    events.write_text("oom 3\noom_kill 1\n")
    observation = _observer(tmp_path, monkeypatch)
    observation.start()
    membership.unlink()
    (tmp_path / "self").mkdir()
    (tmp_path / "self/cgroup").write_text("0::/worker" if shared_group else "0::/")
    events.write_text("oom 7\noom_kill 2\n")
    (root / "memory.events").write_text("oom 99\noom_kill 99\n")
    meminfo.write_text("MemAvailable: 1024 kB\n")
    result = observation.finish()
    assert result["mem_available_mb_at_exit"] == 1
    deltas = {k: v for k, v in result.items() if k.endswith("_delta")}
    assert deltas == ({"oom_event_delta": 4, "oom_kill_delta": 1} if shared_group else {})


def test_flow_persists_origin_failure_from_execution_result(monkeypatch, tmp_path):
    from chipcompiler.data import EccStep, Workspace
    from chipcompiler.diagnostics.model import StructuredStepError
    from chipcompiler.engine.flow.runner import EngineFlow
    from chipcompiler.engine.step.execution import StepExecutionResult

    workspace = Workspace(directory=tmp_path)
    flow = EngineFlow(workspace)
    ledger = tmp_path / "home/flow.json"
    ledger.parent.mkdir()
    workspace.flow.path = ledger
    flow.add_step("routing", "ecc", "Unstart")
    step = EccStep(name="routing", directory=tmp_path, tool="ecc")
    origin = StructuredStepError("routing.missing_layer", "Unknown layer", facts={"layer": "M9"})
    execution = StepExecutionResult(
        error="worker reported failure",
        elapsed_seconds=1,
        peak_memory_mb=10,
        runtime="0:0:1",
        resource_observation={"oom_kill_delta": 1},
        structured_error=origin.to_dict(),
        substage="read_layers",
    )
    monkeypatch.setattr(
        "chipcompiler.engine.flow.runner.execute_tool_step", lambda *_args, **_kwargs: execution
    )

    flow.run_step(step)
    failure = json.loads(ledger.read_text())["steps"][0]["failure"]
    assert failure == {
        "code": origin.code,
        "kind": "input_error",
        "confidence": "confirmed",
        "summary": origin.message,
        "message": execution.error,
        "facts": {"layer": "M9"},
        "substage": "read_layers",
    }
