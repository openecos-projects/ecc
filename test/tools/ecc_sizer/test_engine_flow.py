import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from chipcompiler.data import EccOutput, EccStep, SkippableStepEnum, StateEnum, StepEnum, Workspace
from chipcompiler.data.flow.document import FlowDocument
from chipcompiler.data.workspace.layout import ChecklistState
from test.flow_fixture import step_fields
from test.geometry_fixture import write_manifest

from ._sizer_helpers import _sizer_runtime, _subflow_states, _workspace


def test_timing_opt_step_result_does_not_require_gds(tmp_path):
    from chipcompiler.engine.flow.runner import EngineFlow

    output_def = tmp_path / "out.def"
    output_verilog = tmp_path / "out.v"
    output_def.write_text("def\n", encoding="utf-8")
    output_verilog.write_text("module gcd; endmodule\n", encoding="utf-8")

    step: Any = EccStep(
        name=SkippableStepEnum.TIMING_OPT.value,
        tool="sizer",
        output=EccOutput(
            def_=output_def,
            verilog=output_verilog,
            gds=tmp_path / "missing.gds",
        ),
    )

    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is True


def test_timing_opt_step_result_requires_declared_geometry_manifest(tmp_path):
    from chipcompiler.engine.flow.runner import EngineFlow

    output_def = tmp_path / "out.def"
    output_verilog = tmp_path / "out.v"
    geometry = tmp_path / "geometry"
    output_def.write_text("def\n", encoding="utf-8")
    output_verilog.write_text("module gcd; endmodule\n", encoding="utf-8")

    step: Any = EccStep(
        name=SkippableStepEnum.TIMING_OPT.value,
        tool="sizer",
        output=EccOutput(
            def_=output_def,
            verilog=output_verilog,
            geometry=geometry,
            geometry_manifest=geometry / "geometry.manifest",
        ),
    )

    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is False
    geometry.mkdir()
    write_manifest(geometry)
    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is True


def test_engine_flow_clears_cached_db_after_successful_sizer_step(tmp_path, monkeypatch):
    import chipcompiler.tools as tools_api
    from chipcompiler.engine.flow import runner as flow_module
    from chipcompiler.engine.flow.runner import EngineFlow

    workspace = _workspace(tmp_path)
    workspace.flow.path = tmp_path / "flow.json"
    # Preferred order is legalization then Timing Opt; a trailing extra
    # legalize sibling after Timing Opt is still a valid cached-DB boundary.
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": SkippableStepEnum.TIMING_OPT.value,
                "tool": "sizer",
                "state": StateEnum.Unstart.value,
                **step_fields(SkippableStepEnum.TIMING_OPT.value, "sizer"),
            },
            {
                "name": StepEnum.LEGALIZATION.value,
                "tool": "ecc",
                "state": StateEnum.Unstart.value,
                **step_fields(StepEnum.LEGALIZATION.value, "ecc"),
            },
        ],
    }

    sizer_step = EccStep(
        name=SkippableStepEnum.TIMING_OPT.value,
        tool="sizer",
        directory=tmp_path / "sizer",
        checklist=ChecklistState(path=tmp_path / "sizer" / "checklist.json"),
        output=EccOutput(
            def_=tmp_path / "sizer.def",
            verilog=tmp_path / "sizer.v",
        ),
    )
    post_sizer_step = EccStep(
        name=StepEnum.LEGALIZATION.value,
        tool="ecc",
        directory=tmp_path / "legalization",
        output=EccOutput(
            def_=tmp_path / "post.def",
            verilog=tmp_path / "post.v",
            gds=tmp_path / "post.gds",
        ),
    )
    pre_sizer_db_closed = []

    class CloseableDb:
        engine = "pre-sizer-db"

        def has_init(self):
            return True

        def close(self):
            pre_sizer_db_closed.append(True)

    engine_flow = EngineFlow(workspace)
    engine_flow.workspace_steps = [sizer_step, post_sizer_step]
    monkeypatch.setattr(engine_flow, "engine_db", CloseableDb())

    worker_db_seen = []
    run_seen = []

    def fake_worker_db(workspace):
        assert pre_sizer_db_closed == [True]
        worker_db_seen.append("post-sizer-db")
        return SimpleNamespace(
            engine="post-sizer-db",
            initialization_error=None,
            create_db_engine=lambda step: True,
        )

    def fake_tool_run(workspace, step, ecc_module, *, replay_attempt, replay_managed):
        del workspace, replay_attempt, replay_managed
        run_seen.append(
            (
                step.tool,
                ecc_module,
            )
        )
        for path in (step.output.def_, step.output.verilog, step.output.gds):
            if path is None:
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as file:
                file.write("\n")
        return True

    monkeypatch.setattr("chipcompiler.engine.flow.runner.EngineDB", fake_worker_db)
    monkeypatch.setattr(tools_api, "run_step", fake_tool_run)
    monkeypatch.setattr(tools_api, "save_layout_image", lambda workspace, step: True)
    monkeypatch.setattr(flow_module, "log_flow", lambda workspace: None)

    assert engine_flow.run_steps() is True
    assert worker_db_seen == ["post-sizer-db"]
    assert pre_sizer_db_closed == [True]
    assert run_seen == [("sizer", "pre-sizer-db"), ("ecc", "post-sizer-db")]


def test_engine_flow_clears_cached_db_after_incomplete_sizer_step(tmp_path, monkeypatch):
    import chipcompiler.tools as tools_api
    from chipcompiler.engine.flow import runner as flow_module
    from chipcompiler.engine.flow.runner import EngineFlow

    workspace = _workspace(tmp_path)
    workspace.flow.path = tmp_path / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": SkippableStepEnum.TIMING_OPT.value,
                "tool": "sizer",
                "state": StateEnum.Unstart.value,
                **step_fields(SkippableStepEnum.TIMING_OPT.value, "sizer"),
            }
        ],
    }
    sizer_step = EccStep(
        name=SkippableStepEnum.TIMING_OPT.value,
        tool="sizer",
        directory=tmp_path / "sizer",
        checklist=ChecklistState(path=tmp_path / "sizer" / "checklist.json"),
        output=EccOutput(
            def_=tmp_path / "sizer.def",
            verilog=tmp_path / "sizer.v",
        ),
    )
    closed = []

    class CloseableDb:
        engine = "pre-sizer-db"

        def has_init(self):
            return True

        def close(self):
            closed.append(True)

    engine_flow = EngineFlow(workspace)
    engine_flow.workspace_steps = [sizer_step]
    monkeypatch.setattr(engine_flow, "engine_db", CloseableDb())
    monkeypatch.setattr(tools_api, "run_step", lambda **kwargs: False)
    monkeypatch.setattr(tools_api, "save_layout_image", lambda workspace, step: True)
    monkeypatch.setattr(flow_module, "log_flow", lambda workspace: None)

    assert engine_flow.run_steps() is False
    assert closed == [True]
    assert engine_flow.engine_db is None


def test_legacy_one_stage_success_is_invalidated_before_skip(tmp_path, monkeypatch):
    from chipcompiler.engine.flow.runner import EngineFlow
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(_sizer_runtime(tmp_path)))
    workspace = _workspace(tmp_path)
    workspace.flow.path = Path(workspace.directory) / "home" / "flow.json"
    workspace.flow.path.parent.mkdir(parents=True, exist_ok=True)
    flow_data: FlowDocument = {
        "schema_version": 3,
        "steps": [
            {
                "name": SkippableStepEnum.TIMING_OPT.value,
                "tool": "sizer",
                "state": StateEnum.Success.value,
                **step_fields(SkippableStepEnum.TIMING_OPT.value, "sizer"),
            },
            {
                "name": StepEnum.ROUTING.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.ROUTING.value, "ecc"),
            },
        ],
    }
    workspace.flow.path.write_text(json.dumps(flow_data), encoding="utf-8")
    workspace.flow.data = flow_data

    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    output_def = Path(step.output.def_)
    output_verilog = Path(step.output.verilog)
    output_def.parent.mkdir(parents=True, exist_ok=True)
    output_def.write_text("unlegalized def\n", encoding="utf-8")
    output_verilog.write_text("module gcd; endmodule\n", encoding="utf-8")
    assert step.subflow.path is not None
    step.subflow.path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "path": str(step.subflow.path),
                "steps": [
                    {
                        "name": "run sizer",
                        "state": StateEnum.Success.value,
                        "runtime": "",
                        "peak memory (mb)": 0,
                        "info": {},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    sizer_builder.build_step_config(workspace, step)
    assert list(_subflow_states(step)) == [
        "run sizer",
        "run legalization",
        "save data",
    ]
    assert set(_subflow_states(step).values()) == {StateEnum.Unstart.value}
    persisted = json.loads(workspace.flow.path.read_text(encoding="utf-8"))
    assert [item["state"] for item in persisted["steps"]] == [
        StateEnum.Unstart.value,
        StateEnum.Unstart.value,
    ]

    engine_flow = EngineFlow(workspace)
    assert not engine_flow.check_state(
        name=SkippableStepEnum.TIMING_OPT.value,
        tool="sizer",
        state=StateEnum.Success,
    )
    assert not engine_flow.check_state(
        name=StepEnum.ROUTING.value,
        tool="ecc",
        state=StateEnum.Success,
    )
