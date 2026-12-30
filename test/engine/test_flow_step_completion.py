import ctypes
import json
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler import tools
from chipcompiler.data import (
    ChecklistState,
    EccOutput,
    EccStep,
    LogPaths,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    StepMetrics,
    SubflowState,
    Workspace,
)
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.tools.ecc.signoff_checklist import refresh_step_checklist
from test.flow_fixture import step_fields


class CompletionObserver:
    """Record on_step_completed deliveries for assertions."""

    def __init__(self):
        self.completed = []

    def on_step_completed(self, _step, state, error=None):
        self.completed.append((state, error))


class TestStepExceptionForcesIncomplete:
    """Regression: tool exception should force Incomplete, never Success."""

    def test_exception_forces_incomplete(self, monkeypatch, tmp_path):
        workspace: Any = Workspace(directory=tmp_path)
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
        engine_flow: Any = EngineFlow(workspace)
        workspace_step = EccStep(name="routing", directory=tmp_path, tool="ecc")
        engine_flow.workspace_steps = [workspace_step]
        engine_flow.engine_db = SimpleNamespace(engine=None)

        def raise_on_run(**_kwargs):
            raise RuntimeError("tool crashed")

        monkeypatch.setattr(tools, "run_step", raise_on_run)
        monkeypatch.setattr(engine_flow, "check_step_result", lambda **_kwargs: True)

        state = engine_flow.run_step(workspace_step)
        assert state == StateEnum.Imcomplete

    def test_native_output_precedes_failure_summary(self, monkeypatch, tmp_path):
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "placement",
                    "tool": "dreamplace",
                    "state": "Unstart",
                    **step_fields("placement", "dreamplace"),
                }
            ],
        }
        log_file = tmp_path / "placement.log"
        workspace_step = EccStep(
            name="placement",
            directory=tmp_path,
            tool="dreamplace",
            log=LogPaths(file=log_file),
        )
        engine_flow: Any = EngineFlow(workspace)
        engine_flow.workspace_steps = [workspace_step]
        engine_flow.engine_db = SimpleNamespace(engine=None)
        monkeypatch.setattr(workspace.logger, "error", print)
        monkeypatch.setattr(workspace.logger, "exception", print)

        def fail_after_native_output(**_kwargs):
            libc = ctypes.CDLL(None)
            libc.fputs(
                b"[native] setup completed\n",
                ctypes.c_void_p.in_dll(libc, "stdout"),
            )
            raise RuntimeError("placement failed")

        monkeypatch.setattr(tools, "run_step", fail_after_native_output)

        assert engine_flow.run_step(workspace_step) == StateEnum.Imcomplete
        contents = log_file.read_text(encoding="utf-8")
        assert contents.index("[native] setup completed") < contents.index(
            "[STEP] placement(dreamplace) failed"
        )

    def test_no_exception_uses_file_check(self, monkeypatch, tmp_path):
        workspace: Any = Workspace(directory=tmp_path)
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
        engine_flow: Any = EngineFlow(workspace)
        workspace_step = EccStep(name="routing", directory=tmp_path, tool="ecc")
        engine_flow.workspace_steps = [workspace_step]
        engine_flow.engine_db = SimpleNamespace(engine=None)

        monkeypatch.setattr(tools, "run_step", lambda **_kwargs: True)
        monkeypatch.setattr(engine_flow, "check_step_result", lambda **_kwargs: True)
        monkeypatch.setattr(tools, "save_layout_image", lambda **_kwargs: True)
        monkeypatch.setattr(tools, "build_step_metrics", lambda **_kwargs: StepMetrics(data={}))

        state = engine_flow.run_step(workspace_step)
        assert state == StateEnum.Success

    def test_marker_persist_failure_does_not_start_tool(self, monkeypatch, tmp_path):
        workspace: Any = Workspace(directory=tmp_path)
        engine_flow: Any = EngineFlow(workspace)
        workspace.flow.data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "placement",
                    "tool": "dreamplace",
                    "state": "Unstart",
                    "info": {},
                    **step_fields("placement", "dreamplace"),
                }
            ],
        }
        workspace_step = EccStep(name="placement", directory=tmp_path, tool="dreamplace")
        engine_flow.workspace_steps = [workspace_step]

        class Observer:
            runtime_operation = {
                "schema": 1,
                "operation_id": "operation-1",
                "runtime_instance_id": "runtime-1",
            }

        monkeypatch.setattr(engine_flow, "save", lambda: False)
        monkeypatch.setattr(
            tools,
            "run_step",
            lambda **_kwargs: pytest.fail("tool must not start without a durable marker"),
        )

        with pytest.raises(RuntimeError, match="failed to persist runtime operation marker"):
            engine_flow.run_step(workspace_step, observer=Observer())

        assert workspace.flow.data["steps"][0] == {
            "name": "placement",
            "tool": "dreamplace",
            "state": "Unstart",
            "info": {},
            **step_fields("placement", "dreamplace"),
        }

    def test_terminal_persist_failure_keeps_recoverable_marker(self, monkeypatch, tmp_path):
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = tmp_path / "flow.json"
        flow_data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "placement",
                    "tool": "dreamplace",
                    "state": "Unstart",
                    "info": {},
                    **step_fields("placement", "dreamplace"),
                }
            ],
        }
        workspace.flow.path.write_text(json.dumps(flow_data), encoding="utf-8")
        workspace.flow.data = flow_data
        engine_flow: Any = EngineFlow(workspace)
        workspace_step = EccStep(name="placement", directory=tmp_path, tool="dreamplace")
        engine_flow.workspace_steps = [workspace_step]
        engine_flow.engine_db = SimpleNamespace(engine=None)

        class Observer:
            runtime_operation = {
                "schema": 1,
                "operation_id": "operation-1",
                "runtime_instance_id": "runtime-1",
            }

        saves = iter([True, False, False])
        monkeypatch.setattr(engine_flow, "save", lambda: next(saves))
        monkeypatch.setattr(tools, "run_step", lambda **_kwargs: True)
        monkeypatch.setattr(engine_flow, "check_step_result", lambda **_kwargs: True)

        with pytest.raises(RuntimeError, match="failed to persist terminal state"):
            engine_flow.run_step(workspace_step, observer=Observer())

        step = workspace.flow.data["steps"][0]
        assert step["state"] == StateEnum.Ongoing.value
        assert step["info"]["runtime_operation"]["operation_id"] == "operation-1"

    def test_fatal_completion_commit_restores_ongoing_flow_marker(self, monkeypatch, tmp_path):
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = tmp_path / "flow.json"
        workspace.flow.data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "placement",
                    "tool": "dreamplace",
                    "state": "Unstart",
                    "info": {},
                    **step_fields("placement", "dreamplace"),
                }
            ],
        }
        workspace.flow.path.write_text(json.dumps(workspace.flow.data), encoding="utf-8")
        engine_flow: Any = EngineFlow(workspace)
        workspace_step = EccStep(name="placement", directory=tmp_path, tool="dreamplace")
        engine_flow.workspace_steps = [workspace_step]
        engine_flow.engine_db = SimpleNamespace(engine=None)

        class Observer:
            fatal_observer = True
            runtime_operation = {
                "schema": 1,
                "operation_id": "operation-1",
                "runtime_instance_id": "runtime-1",
            }

            def on_step_completed(self, _step, _state, _error=None):
                raise RuntimeError("snapshot commit failed")

        monkeypatch.setattr(tools, "run_step", lambda **_kwargs: True)
        monkeypatch.setattr(engine_flow, "check_step_result", lambda **_kwargs: True)

        with pytest.raises(RuntimeError, match="snapshot commit failed"):
            engine_flow.run_step(workspace_step, observer=Observer())

        persisted = json.loads(workspace.flow.path.read_text(encoding="utf-8"))["steps"][0]
        assert persisted["state"] == StateEnum.Ongoing.value
        assert persisted["info"]["runtime_operation"]["operation_id"] == "operation-1"

    def test_result_check_system_exit_still_finalizes_step(self, monkeypatch, tmp_path):
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = tmp_path / "flow.json"
        workspace.flow.data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "placement",
                    "tool": "dreamplace",
                    "state": "Unstart",
                    "info": {},
                    **step_fields("placement", "dreamplace"),
                }
            ],
        }
        workspace.flow.path.write_text(json.dumps(workspace.flow.data), encoding="utf-8")
        engine_flow: Any = EngineFlow(workspace)
        workspace_step = EccStep(name="placement", directory=tmp_path, tool="dreamplace")
        engine_flow.workspace_steps = [workspace_step]
        engine_flow.engine_db = SimpleNamespace(engine=None)
        completed = []

        class Observer:
            runtime_operation = {
                "schema": 1,
                "operation_id": "operation-1",
                "runtime_instance_id": "runtime-1",
            }

            def on_step_completed(self, _step, state, error=None):
                completed.append((state, error))

        monkeypatch.setattr(tools, "run_step", lambda **_kwargs: True)
        monkeypatch.setattr(
            engine_flow,
            "check_step_result",
            lambda **_kwargs: (_ for _ in ()).throw(SystemExit(0)),
        )

        assert engine_flow.run_step(workspace_step, observer=Observer()) == StateEnum.Imcomplete
        assert completed == [
            (
                StateEnum.Imcomplete,
                "placement(dreamplace) exited unexpectedly (code 0).",
            )
        ]
        persisted_step = json.loads(workspace.flow.path.read_text(encoding="utf-8"))["steps"][0]
        assert persisted_step["state"] == StateEnum.Imcomplete.value
        assert persisted_step["info"] == {}

    @pytest.mark.parametrize("exit_code", [0, 1])
    def test_system_exit_is_incomplete_and_preserves_error(self, monkeypatch, tmp_path, exit_code):
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = tmp_path / "flow.json"
        flow_data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "placement",
                    "tool": "dreamplace",
                    "state": "Unstart",
                    "info": {},
                    **step_fields("placement", "dreamplace"),
                }
            ],
        }
        workspace.flow.path.write_text(json.dumps(flow_data), encoding="utf-8")
        workspace.flow.data = flow_data
        engine_flow: Any = EngineFlow(workspace)
        subflow_path = tmp_path / "subflow.json"
        workspace_step = EccStep(
            name="placement",
            directory=tmp_path,
            tool="dreamplace",
            subflow=SubflowState(
                path=subflow_path,
                steps=[{"name": "run placement", "state": "Ongoing"}],
            ),
        )
        engine_flow.workspace_steps = [workspace_step]
        engine_flow.engine_db = SimpleNamespace(engine=None)
        completed = []

        class Observer:
            runtime_operation = {
                "schema": 1,
                "operation_id": "operation-1",
                "runtime_instance_id": "runtime-1",
            }

            def on_step_started(self, _step):
                marker = workspace.flow.data["steps"][0]["info"]["runtime_operation"]
                assert marker["operation_id"] == "operation-1"
                assert marker["started_at"] > 0

            def on_step_completed(self, _step, state, error=None):
                completed.append((state, error))

        monkeypatch.setattr(
            tools, "run_step", lambda **_kwargs: (_ for _ in ()).throw(SystemExit(exit_code))
        )

        assert engine_flow.run_step(workspace_step, observer=Observer()) == StateEnum.Imcomplete
        assert completed == [
            (
                StateEnum.Imcomplete,
                f"placement(dreamplace) exited unexpectedly (code {exit_code}).",
            )
        ]
        assert workspace.flow.data["steps"][0]["info"] == {}
        interrupted_step = json.loads(subflow_path.read_text(encoding="utf-8"))["steps"][0]
        assert interrupted_step["name"] == "run placement"
        assert interrupted_step["state"] == StateEnum.Imcomplete.value
        assert interrupted_step["runtime"] == "0:0:0"
        assert interrupted_step["peak memory (mb)"] >= 0


class TestRunStepReturnContract:
    """Regression: a non-success run_step() return must fail the step, never Success."""

    @staticmethod
    def _make_flow(tmp_path, name, tool, output):
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = tmp_path / "flow.json"
        flow_data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": name,
                    "tool": tool,
                    "state": "Unstart",
                    **step_fields(name, tool),
                }
            ],
        }
        workspace.flow.path.write_text(json.dumps(flow_data), encoding="utf-8")
        engine_flow: Any = EngineFlow(workspace)
        workspace_step = EccStep(name=name, directory=tmp_path, tool=tool, output=output)
        engine_flow.workspace_steps = [workspace_step]
        engine_flow.engine_db = SimpleNamespace(engine=None)
        return engine_flow, workspace, workspace_step

    @staticmethod
    def _valid_route_output(tmp_path):
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        for name in ("routing.def", "routing.v", "routing.gds"):
            (output_dir / name).write_text("content\n", encoding="utf-8")
        return EccOutput(
            def_=output_dir / "routing.def",
            verilog=output_dir / "routing.v",
            gds=output_dir / "routing.gds",
        )

    @pytest.mark.parametrize(
        "returned",
        [
            False,
            None,
            StateEnum.Success,
            StateEnum.Imcomplete,
            StateEnum.Invalid,
            StateEnum.Pending,
            StateEnum.Unstart,
            StateEnum.Ongoing,
        ],
    )
    def test_non_success_return_forces_incomplete(self, monkeypatch, tmp_path, returned):
        engine_flow, workspace, workspace_step = self._make_flow(
            tmp_path, "routing", "ecc", self._valid_route_output(tmp_path)
        )
        observer = CompletionObserver()
        monkeypatch.setattr(tools, "run_step", lambda **_kwargs: returned)
        monkeypatch.setattr(tools, "save_layout_image", lambda **_kwargs: True)

        state = engine_flow.run_step(workspace_step, observer=observer)

        assert state == StateEnum.Imcomplete
        persisted_step = json.loads(workspace.flow.path.read_text(encoding="utf-8"))["steps"][0]
        assert persisted_step["state"] == StateEnum.Imcomplete.value
        assert observer.completed == [
            (
                StateEnum.Imcomplete,
                f"routing(ecc) reported failure (run_step returned {returned!r}).",
            )
        ]

    def test_success_returns_reach_success(self, monkeypatch, tmp_path):
        engine_flow, workspace, workspace_step = self._make_flow(
            tmp_path, "routing", "ecc", self._valid_route_output(tmp_path)
        )
        observer = CompletionObserver()
        monkeypatch.setattr(tools, "run_step", lambda **_kwargs: True)
        monkeypatch.setattr(tools, "save_layout_image", lambda **_kwargs: True)
        monkeypatch.setattr(tools, "build_step_metrics", lambda **_kwargs: StepMetrics(data={}))

        state = engine_flow.run_step(workspace_step, observer=observer)

        assert state == StateEnum.Success
        persisted_step = json.loads(workspace.flow.path.read_text(encoding="utf-8"))["steps"][0]
        assert persisted_step["state"] == StateEnum.Success.value
        assert observer.completed == [(StateEnum.Success, None)]

    def test_headless_step_commits_success(self, monkeypatch, tmp_path):
        from chipcompiler.tools.ecc.headless import save_headless

        output = self._valid_route_output(tmp_path)
        output.geometry_manifest = tmp_path / "output/geometry/geometry.manifest"
        flow, workspace, step = self._make_flow(tmp_path, "routing", "ecc", output)
        monkeypatch.setattr(tools, "run_step", lambda **_: save_headless(step, None, None, None))
        monkeypatch.setattr(tools, "save_layout_image", lambda **_: True)
        monkeypatch.setattr(tools, "build_step_metrics", lambda **_: StepMetrics(data={}))
        assert flow.run_step(step) == StateEnum.Success
        assert json.loads(workspace.flow.path.read_text())["steps"][0]["state"] == "Success"
        assert output.geometry_manifest is not None
        assert not output.geometry_manifest.exists()

    def test_sizer_bool_return_keeps_success_contract(self, monkeypatch, tmp_path):
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        def_path = output_dir / "sized.def"
        verilog_path = output_dir / "sized.v"
        def_path.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n", encoding="utf-8")
        verilog_path.write_text("module gcd; endmodule\n", encoding="utf-8")
        engine_flow, workspace, workspace_step = self._make_flow(
            tmp_path,
            SkippableStepEnum.TIMING_OPT.value,
            "sizer",
            EccOutput(def_=def_path, verilog=verilog_path),
        )
        observer = CompletionObserver()
        monkeypatch.setattr(tools, "run_step", lambda **_kwargs: True)
        monkeypatch.setattr(tools, "save_layout_image", lambda **_kwargs: True)
        monkeypatch.setattr(tools, "build_step_metrics", lambda **_kwargs: StepMetrics(data={}))

        state = engine_flow.run_step(workspace_step, observer=observer)

        assert state == StateEnum.Success
        persisted_step = json.loads(workspace.flow.path.read_text(encoding="utf-8"))["steps"][0]
        assert persisted_step["state"] == StateEnum.Success.value
        assert observer.completed == [(StateEnum.Success, None)]


def test_engine_flow_refreshes_home_checklist_after_harden_success(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.path = home / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.HARDEN.value,
                "tool": "ecc",
                "state": StateEnum.Unstart.value,
                **step_fields(StepEnum.HARDEN.value, "ecc"),
            }
        ],
    }
    workspace.flow.path.write_text(json.dumps(workspace.flow.data), encoding="utf-8")
    # A Harden-entry workspace declares its parasitics instead of running RCX.
    workspace.pdk.spef = tmp_path / "gcd.spef"
    lef = tmp_path / "gcd.lef"
    lib = tmp_path / "gcd.lib"
    gds = tmp_path / "gcd.gds"
    gds.write_bytes(b"GDS")
    lef.write_text("LEF")
    lib.write_text("LIB")
    workspace_step = EccStep(
        name=StepEnum.HARDEN.value,
        directory=tmp_path / "harden_ecc",
        tool="ecc",
        output=EccOutput(lef=lef, lib=lib, gds=gds),
        checklist=ChecklistState(path=tmp_path / "harden_ecc" / "checklist.json"),
    )
    engine_flow: Any = EngineFlow(workspace)
    engine_flow.workspace_steps = [workspace_step]
    engine_flow.engine_db = SimpleNamespace(engine=None)

    def run_tool_step(**_kwargs):
        refresh_step_checklist(workspace, workspace_step)
        items = {
            item["id"]: item
            for item in json.loads((home / "checklist.json").read_text(encoding="utf-8"))[
                "checklist"
            ]
        }
        assert items["flow.harden.completed"]["state"] == "failed"
        assert "Ongoing" in items["flow.harden.completed"]["summary"]
        return True

    monkeypatch.setattr(tools, "run_step", run_tool_step)
    monkeypatch.setattr(tools, "save_layout_image", lambda **_kwargs: True)
    monkeypatch.setattr(tools, "build_step_metrics", lambda **_kwargs: None)

    assert engine_flow.run_step(workspace_step) == StateEnum.Success
    items = {
        item["id"]: item
        for item in json.loads((home / "checklist.json").read_text(encoding="utf-8"))["checklist"]
    }
    assert items["flow.harden.completed"]["state"] == "pass"
    assert items["flow.harden.completed"]["blocked"] is False
