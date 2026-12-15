import json
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.data import (
    EccOutput,
    EccStep,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    SubflowState,
    Workspace,
    YosysOutput,
    YosysStep,
)
from chipcompiler.engine.flow.runner import EngineFlow
from test.flow_fixture import step_directory, step_fields


def _none_workspace() -> Any:
    return None


def test_check_step_result_synthesis_uses_common_verilog(tmp_path):
    verilog = tmp_path / "gcd.v"
    verilog.write_text("module gcd; endmodule\n")
    step = YosysStep(name=StepEnum.SYNTHESIS.value, output=YosysOutput(verilog=verilog))
    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is True


def test_check_step_result_harden_reads_ecc_only_lef_lib(tmp_path):
    lef = tmp_path / "gcd.lef"
    lib = tmp_path / "gcd.lib"
    lef.write_text("")
    lib.write_text("")
    step = EccStep(name=StepEnum.HARDEN.value, output=EccOutput(lef=lef, lib=lib))
    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is True
    # missing lib -> not success
    step_missing = EccStep(
        name=StepEnum.HARDEN.value,
        output=EccOutput(lef=lef, lib=tmp_path / "missing.lib"),
    )
    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step_missing) is False


def test_check_step_result_default_requires_def_verilog(tmp_path):
    for name in ("gcd.def", "gcd.v"):
        (tmp_path / name).write_text("")
    step = EccStep(
        name=StepEnum.PLACEMENT.value,
        output=EccOutput(
            def_=tmp_path / "gcd.def",
            verilog=tmp_path / "gcd.v",
        ),
    )
    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is True


def test_check_step_result_placement_only_requires_def_and_verilog(tmp_path):
    def_file = tmp_path / "gcd.def"
    verilog_file = tmp_path / "gcd.v"
    def_file.write_text("", encoding="utf-8")
    verilog_file.write_text("", encoding="utf-8")
    step = EccStep(
        name=StepEnum.PLACEMENT.value,
        tool="dreamplace",
        output=EccOutput(
            def_=def_file,
            verilog=verilog_file,
            gds=tmp_path / "missing.gds",
        ),
        subflow=SubflowState(
            steps=[
                {
                    "name": "run placement",
                    "state": StateEnum.Success.value,
                    "info": {"placement_only": True},
                }
            ]
        ),
    )

    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is True
    def_file.unlink()
    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is False


def test_check_step_result_timing_opt_does_not_require_gds(tmp_path):
    (tmp_path / "gcd.def").write_text("")
    (tmp_path / "gcd.v").write_text("")
    step = EccStep(
        name=SkippableStepEnum.TIMING_OPT.value,
        output=EccOutput(def_=tmp_path / "gcd.def", verilog=tmp_path / "gcd.v"),
    )
    # gds intentionally absent; timing-opt result must still succeed.
    assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is True


@pytest.mark.parametrize(
    "spef_paths",
    [
        pytest.param([], id="empty"),
        pytest.param(None, id="nonempty"),  # replaced with tmp_path-based list below
    ],
)
def test_rcx_to_sta_spef_transfer(monkeypatch, tmp_path, spef_paths):
    # create_step_workspaces copies the RCX step's spef list onto the following
    # STA step. The legacy `get("spef", [])` forwarded the predecessor's own list
    # object even when empty, so the handoff must preserve object identity (not
    # substitute a fresh list) for both the empty and nonempty cases.
    import chipcompiler.tools as tools_api
    from chipcompiler.data import OriginDesign

    if spef_paths is None:
        spef_paths = [tmp_path / "gcd_c.spef", tmp_path / "gcd_r.spef"]

    workspace: Any = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )

    rcx_output = EccOutput(spef=spef_paths)
    prebuilt = {
        StepEnum.RCX.value: EccStep(name=StepEnum.RCX.value, tool="ecc", output=rcx_output),
        StepEnum.STA.value: EccStep(name=StepEnum.STA.value, tool="ecc"),
    }

    def fake_create_step(workspace, step, eda, **kwargs):
        return prebuilt[step]

    monkeypatch.setattr(tools_api, "create_step", fake_create_step)

    flow: Any = EngineFlow(workspace)
    # load() leaves flow.data empty (no flow.path); set the steps for this test.
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.RCX.value,
                "tool": "ecc",
                **step_fields(StepEnum.RCX.value, "ecc"),
            },
            {
                "name": StepEnum.STA.value,
                "tool": "ecc",
                **step_fields(StepEnum.STA.value, "ecc"),
            },
        ],
    }
    flow.create_step_workspaces()

    sta_step = flow.get_workspace_step(StepEnum.STA.value)
    assert isinstance(sta_step, EccStep)
    assert sta_step.output.spef == spef_paths  # content transferred from RCX
    assert sta_step.output.spef is rcx_output.spef  # same object, per legacy contract


def test_create_step_workspaces_can_preserve_existing_configs(monkeypatch, tmp_path):
    import chipcompiler.tools as tools_api
    from chipcompiler.data import OriginDesign

    workspace: Any = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    initialize_config_values = []

    def fake_create_step(workspace, step, eda, **kwargs):
        initialize_config_values.append(kwargs["initialize_config"])
        return EccStep(name=step, tool=eda)

    monkeypatch.setattr(tools_api, "create_step", fake_create_step)

    flow: Any = EngineFlow(workspace)
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "floorplan",
                "tool": "ecc",
                **step_fields("floorplan", "ecc"),
            }
        ],
    }
    flow.create_step_workspaces(initialize_config=False)

    assert initialize_config_values == [False]


def test_checker_step_uses_latest_pnr_input(monkeypatch, tmp_path):
    import chipcompiler.tools as tools_api
    from chipcompiler.data import OriginDesign

    workspace: Any = Workspace(
        directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd")
    )
    inputs = []
    outputs = {
        "routing": EccOutput(def_=tmp_path / "routing.def", verilog=tmp_path / "routing.v"),
        "filler": EccOutput(def_=tmp_path / "filler.def", verilog=tmp_path / "filler.v"),
    }

    def fake_create_step(workspace, step, eda, **kwargs):
        inputs.append((step, kwargs["input_def"], kwargs["input_verilog"]))
        return EccStep(name=step, tool=eda, output=outputs.get(step, EccOutput()))

    monkeypatch.setattr(tools_api, "create_step", fake_create_step)
    flow: Any = EngineFlow(workspace)
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "category": "PNR",
                **step_directory("routing", "ecc"),
            },
            {
                "name": "filler",
                "tool": "ecc",
                "category": "PNR",
                **step_directory("filler", "ecc"),
            },
            {
                "name": "drc",
                "tool": "ecc",
                "category": "CHECKER",
                **step_directory("drc", "ecc"),
            },
            {
                "name": "lvs",
                "tool": "ecc",
                "category": "CHECKER",
                **step_directory("lvs", "ecc"),
            },
        ],
    }

    flow.create_step_workspaces()

    assert inputs[2:] == [
        ("drc", outputs["filler"].def_, outputs["filler"].verilog),
        ("lvs", outputs["filler"].def_, outputs["filler"].verilog),
    ]


def test_checker_step_can_select_explicit_input_step(monkeypatch, tmp_path):
    import chipcompiler.tools as tools_api
    from chipcompiler.data import OriginDesign

    workspace: Any = Workspace(
        directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd")
    )
    inputs = []
    outputs = {
        "routing": EccOutput(def_=tmp_path / "routing.def", verilog=tmp_path / "routing.v"),
        "filler": EccOutput(def_=tmp_path / "filler.def", verilog=tmp_path / "filler.v"),
    }

    def fake_create_step(workspace, step, eda, **kwargs):
        inputs.append((step, kwargs["input_def"]))
        return EccStep(name=step, tool=eda, output=outputs.get(step, EccOutput()))

    monkeypatch.setattr(tools_api, "create_step", fake_create_step)
    flow: Any = EngineFlow(workspace)
    flow.workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": "routing",
                "tool": "ecc",
                "category": "PNR",
                **step_directory("routing", "ecc"),
            },
            {
                "name": "filler",
                "tool": "ecc",
                "category": "PNR",
                **step_directory("filler", "ecc"),
            },
            {
                "name": "drc",
                "tool": "ecc",
                "category": "CHECKER",
                "input_step": "routing",
                **step_directory("drc", "ecc"),
            },
        ],
    }

    flow.create_step_workspaces()

    assert inputs[-1] == ("drc", outputs["routing"].def_)


# --- Phase 2: Silent failure regression tests ---


class TestCheckStepResultRcx:
    """Regression: RCX check_step_result was always True (bug fixed in Phase 1)."""

    def test_rcx_fails_when_spef_missing(self, tmp_path):
        spef = tmp_path / "missing.spef"
        step = EccStep(
            name=StepEnum.RCX.value,
            output=EccOutput(spef=[spef]),
        )
        assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is False

    def test_rcx_succeeds_when_all_spef_exist(self, tmp_path):
        spef1 = tmp_path / "corner1.spef"
        spef2 = tmp_path / "corner2.spef"
        spef1.write_text("*SPEF\n")
        spef2.write_text("*SPEF\n")
        step = EccStep(
            name=StepEnum.RCX.value,
            output=EccOutput(spef=[spef1, spef2]),
        )
        assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is True

    def test_rcx_fails_with_empty_spef_list(self, tmp_path):
        step = EccStep(
            name=StepEnum.RCX.value,
            output=EccOutput(spef=[]),
        )
        assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is False

    def test_rcx_fails_when_spef_is_zero_byte(self, tmp_path):
        spef = tmp_path / "corner1.spef"
        spef.write_text("")
        step = EccStep(
            name=StepEnum.RCX.value,
            output=EccOutput(spef=[spef]),
        )
        assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is False

    def test_rcx_fails_when_one_of_two_spef_missing(self, tmp_path):
        spef1 = tmp_path / "corner1.spef"
        spef1.write_text("*SPEF\n")
        spef2 = tmp_path / "corner2.spef"
        step = EccStep(
            name=StepEnum.RCX.value,
            output=EccOutput(spef=[spef1, spef2]),
        )
        assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is False

    def test_rcx_fails_when_output_is_not_ecc_output(self, tmp_path):
        step = YosysStep(name=StepEnum.RCX.value, tool="yosys")
        assert EngineFlow(Workspace(directory=tmp_path)).check_step_result(step) is False


class TestCreateStepFailureBreaksChain:
    """Regression: create_step(None) must break the flow chain and mark step Incomplete."""

    def test_none_step_breaks_loop(self, monkeypatch, tmp_path):
        flow_path = tmp_path / "flow.json"
        flow_data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "synthesis",
                    "tool": "yosys",
                    "state": "Unstart",
                    **step_fields("synthesis", "yosys"),
                },
                {
                    "name": "floorplan",
                    "tool": "ecc",
                    "state": "Unstart",
                    **step_fields("floorplan", "ecc"),
                },
            ],
        }
        flow_path.write_text(json.dumps(flow_data), encoding="utf-8")
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = flow_path
        workspace.flow.data = json.loads(json.dumps(flow_data))
        engine_flow: Any = EngineFlow(workspace)

        call_count = [0]

        def fake_create_step(*args, **kwargs):
            call_count[0] += 1
            if kwargs.get("step") == "floorplan":
                return None  # simulate tool not found
            return EccStep(name=kwargs["step"], directory=tmp_path, tool=kwargs.get("eda", ""))

        import chipcompiler.tools as tools_mod

        monkeypatch.setattr(tools_mod, "create_step", fake_create_step)
        engine_flow.create_step_workspaces()

        # Only Synthesis should be created; Floorplan fails and the chain stops.
        assert len(engine_flow.workspace_steps) == 1
        assert engine_flow.workspace_steps[0].name == "synthesis"
        assert call_count[0] == 2  # Synthesis + Floorplan

        # Floorplan should be marked Incomplete in flow data
        fp_step = next(s for s in workspace.flow.data["steps"] if s["name"] == "floorplan")
        assert fp_step["state"] == StateEnum.Imcomplete.value

    def test_run_steps_returns_false_when_steps_skipped(self, monkeypatch, tmp_path):
        """run_steps must return False when create_step skipped steps."""
        flow_path = tmp_path / "flow.json"
        flow_data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "synthesis",
                    "tool": "yosys",
                    "state": "Unstart",
                    **step_fields("synthesis", "yosys"),
                },
                {
                    "name": "floorplan",
                    "tool": "ecc",
                    "state": "Unstart",
                    **step_fields("floorplan", "ecc"),
                },
            ],
        }
        flow_path.write_text(json.dumps(flow_data), encoding="utf-8")
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = flow_path
        workspace.flow.data = json.loads(json.dumps(flow_data))
        engine_flow: Any = EngineFlow(workspace)

        # Only create SYNTHESIS
        engine_flow.workspace_steps = [EccStep(name="synthesis", directory=tmp_path, tool="yosys")]

        # run_steps: only 1 of 2 steps created
        monkeypatch.setattr(engine_flow, "run_step", lambda ws, **kw: StateEnum.Success)
        monkeypatch.setattr(
            workspace,
            "logger",
            type(
                "L",
                (),
                {
                    "log_section": lambda self, *a: None,
                    "error": lambda self, *a, **kw: None,
                    "info": lambda self, *a, **kw: None,
                    "warning": lambda self, *a, **kw: None,
                },
            )(),
        )

        result = engine_flow.run_steps()
        assert result is False


class TestEccRunStepReturnType:
    """Regression: ecc/runner.py run_step must return bool, not StateEnum."""

    def test_returns_false_when_not_available(self, monkeypatch):
        from chipcompiler.tools.ecc import runner as ecc_runner

        monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: False)
        result = ecc_runner.run_step(
            workspace=_none_workspace(),
            step=EccStep(name="FLOORPLAN", directory=None, tool="ecc"),
        )
        assert result is False
        assert isinstance(result, bool)


class TestKlayoutRunStep:
    """KLayout run_step dispatches post-harden steps and fails closed when unhandled."""

    def test_uninstalled_step_raises_not_implemented(self, tmp_path):
        pytest.importorskip("klayout")
        from chipcompiler.data import EccStep, ToolName, Workspace
        from chipcompiler.tools.klayout_tool.runner import run_step

        with pytest.raises(NotImplementedError, match="unregistered_klayout_step"):
            run_step(
                Workspace(directory=tmp_path),
                EccStep(name="unregistered_klayout_step", tool=ToolName.KLAYOUT.value),
            )


class TestMandatoryArtifactFailure:
    """Tool exits normally but required artifact missing → state must be Incomplete."""

    def test_synthesis_missing_verilog_gives_incomplete(self, monkeypatch, tmp_path):
        from chipcompiler.data import YosysOutput, YosysStep

        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = tmp_path / "flow.json"
        workspace.flow.data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "synthesis",
                    "tool": "yosys",
                    "state": "Unstart",
                    **step_fields("synthesis", "yosys"),
                }
            ],
        }
        engine_flow: Any = EngineFlow(workspace)
        ws_step = YosysStep(
            name="synthesis",
            directory=tmp_path,
            tool="yosys",
            output=YosysOutput(verilog=tmp_path / "missing.v"),
        )
        engine_flow.workspace_steps = [ws_step]

        monkeypatch.setattr("chipcompiler.tools.run_step", lambda **kw: True)
        monkeypatch.setattr("chipcompiler.tools.save_layout_image", lambda **kw: True)
        monkeypatch.setattr("chipcompiler.tools.build_step_metrics", lambda **kw: None)

        state = engine_flow.run_step(ws_step)
        assert state == StateEnum.Imcomplete

    def test_harden_missing_lef_gives_incomplete(self, monkeypatch, tmp_path):
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = tmp_path / "flow.json"
        workspace.flow.data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "HARDEN",
                    "tool": "ecc",
                    "state": "Unstart",
                    **step_fields("HARDEN", "ecc"),
                }
            ],
        }
        engine_flow: Any = EngineFlow(workspace)
        ws_step = EccStep(
            name="HARDEN",
            directory=tmp_path,
            tool="ecc",
            output=EccOutput(
                lef=tmp_path / "missing.lef",
                lib=tmp_path / "gcd.lib",
            ),
        )
        (tmp_path / "gcd.lib").write_text("")
        engine_flow.workspace_steps = [ws_step]

        monkeypatch.setattr("chipcompiler.tools.run_step", lambda **kw: True)

        state = engine_flow.run_step(ws_step)
        assert state == StateEnum.Imcomplete

    def test_floorplan_missing_gds_succeeds(self, monkeypatch, tmp_path):
        (tmp_path / "home").mkdir()
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = tmp_path / "flow.json"
        workspace.flow.data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "FLOORPLAN",
                    "tool": "ecc",
                    "state": "Unstart",
                    **step_fields("FLOORPLAN", "ecc"),
                }
            ],
        }
        engine_flow: Any = EngineFlow(workspace)
        ws_step = EccStep(
            name="FLOORPLAN",
            directory=tmp_path,
            tool="ecc",
            output=EccOutput(
                def_=tmp_path / "gcd.def",
                verilog=tmp_path / "gcd.v",
            ),
        )
        (tmp_path / "gcd.def").write_text("")
        (tmp_path / "gcd.v").write_text("")
        engine_flow.workspace_steps = [ws_step]
        engine_flow.engine_db = SimpleNamespace(engine=None)

        monkeypatch.setattr("chipcompiler.tools.run_step", lambda **kw: True)
        monkeypatch.setattr("chipcompiler.tools.save_layout_image", lambda **kw: True)
        monkeypatch.setattr("chipcompiler.tools.build_step_metrics", lambda **kw: None)

        state = engine_flow.run_step(ws_step)
        assert state == StateEnum.Success

    def test_exception_with_partial_output_gives_incomplete(self, monkeypatch, tmp_path):
        workspace: Any = Workspace(directory=tmp_path)
        workspace.flow.path = tmp_path / "flow.json"
        workspace.flow.data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "FLOORPLAN",
                    "tool": "ecc",
                    "state": "Unstart",
                    **step_fields("FLOORPLAN", "ecc"),
                }
            ],
        }
        engine_flow: Any = EngineFlow(workspace)
        ws_step = EccStep(
            name="FLOORPLAN",
            directory=tmp_path,
            tool="ecc",
            output=EccOutput(
                def_=tmp_path / "gcd.def",
            ),
        )
        (tmp_path / "gcd.def").write_text("")
        engine_flow.workspace_steps = [ws_step]

        def crash(**kw):
            raise RuntimeError("tool crashed mid-execution")

        monkeypatch.setattr("chipcompiler.tools.run_step", crash)

        state = engine_flow.run_step(ws_step)
        assert state == StateEnum.Imcomplete
