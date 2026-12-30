import json
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from chipcompiler.data import (
    PDK,
    EccData,
    EccFeature,
    EccStep,
    OriginDesign,
    Parameters,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    StepInput,
    Workspace,
)
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from test.tools.ecc.fakes import FakeLogger


class FakeEccModule:
    instances = []

    def __init__(self):
        self.calls = []
        FakeEccModule.instances.append(self)

    def init_config(self, **kwargs):
        self.calls.append(("init_config", kwargs))

    def is_db_data_exists(self, path):
        self.calls.append(("is_db_data_exists", path))
        return False

    def load_data(self, path):
        self.calls.append(("load_data", path))
        return True

    def init_techlef(self, path):
        self.calls.append(("init_techlef", path))

    def init_lefs(self, paths):
        self.calls.append(("init_lefs", paths))

    def read_def(self, path):
        self.calls.append(("read_def", path))
        return True

    def read_verilog(self, **kwargs):
        self.calls.append(("read_verilog", kwargs))
        return True

    def read_lvs_verilog(self, path, top_module):
        self.calls.append(("read_lvs_verilog", path, top_module))

    def close(self):
        self.calls.append(("close",))


class FakeSubFlow:
    def __init__(self, *args, **kwargs):
        self.updates = []

    def update_step(self, **kwargs):
        self.updates.append(kwargs)


@pytest.mark.parametrize(
    ("parameters", "expected_calls"),
    [({}, 1), ({"run_analysis": True}, 1), ({"run_analysis": False}, 0)],
)
def test_run_analysis_switch(parameters, expected_calls, tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, parameters=Parameters(data=parameters))
    step = EccStep(name=StepEnum.POST_FLOORPLAN.value)
    metrics = Mock()
    checklist = Mock()
    monkeypatch.setattr(ecc_runner, "build_step_metrics", metrics)
    monkeypatch.setattr(ecc_runner, "EccChecklist", checklist)

    ecc_runner.run_analysis(workspace=workspace, step=step, subflow=Mock())

    assert metrics.call_count == expected_calls
    assert checklist.call_count == expected_calls
    assert checklist.return_value.check.call_count == expected_calls


@pytest.mark.parametrize("post_ok", [True, False])
def test_split_floorplan_runs_pre_and_post_phases_independently(monkeypatch, tmp_path, post_ok):
    calls = []
    saved_steps = []
    analyzed_steps = []

    class FakeFloorplanModule:
        def set_net(self, net_name, net_type):
            calls.append(("set_net", net_name, net_type))

        def init_fp(self, config):
            calls.append(("init_fp", config))

        def run_simple_fp(self):
            calls.append(("run_simple_fp",))

        def capture_clock_tree_topology(self, stage):
            pass

        def run_fp(self):
            calls.append(("run_fp",))
            return post_ok

        def destroy_fp(self):
            calls.append(("destroy_fp",))

    floorplan_config = tmp_path / "floorplan_ecc.json"
    original_config = json.loads(
        (
            Path(__file__).resolve().parents[3]
            / "chipcompiler/tools/ecc/configs/defaults/floorplan_ecc.json"
        ).read_text()
    )
    original_config["macro_placer"].update(
        {"mode": "file", "file_path": "old_locations.txt", "macro_placement_halo": 5.0}
    )
    original_config["io_placer"].update({"mode": "file", "file_path": "io_pins.txt"})
    floorplan_config.write_text(json.dumps(original_config))
    simple_floorplan_config = floorplan_config.with_stem("floorplan_ecc_simple")
    macro_location = tmp_path / "macro_location.tcl"
    macro_location.write_text("# macro locations\n")
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"clock": "clk"}),
        config={
            StepEnum.FLOORPLAN.value: floorplan_config,
            "macro_location": macro_location,
        },
    )
    module = FakeFloorplanModule()

    subflow = FakeSubFlow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **_: subflow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kwargs: module)
    monkeypatch.setattr(
        ecc_runner,
        "save_data",
        lambda **kwargs: saved_steps.append(kwargs["step"].name) or True,
    )
    monkeypatch.setattr(
        ecc_runner,
        "run_analysis",
        lambda **kwargs: analyzed_steps.append(kwargs["step"].name),
    )

    assert ecc_runner.run_pre_floorplan(
        workspace=workspace,
        step=EccStep(name=StepEnum.PRE_FLOORPLAN.value),
    )
    assert calls == [
        ("set_net", "clk", "CLOCK"),
        ("init_fp", str(simple_floorplan_config)),
        ("run_simple_fp",),
        ("destroy_fp",),
    ]
    expected = deepcopy(original_config)
    expected["macro_placer"].pop("mode")
    expected["macro_placer"]["file_path"] = ""
    assert json.loads(simple_floorplan_config.read_text()) == expected
    assert json.loads(floorplan_config.read_text()) == original_config

    subflow.updates.clear()
    assert (
        ecc_runner.run_post_floorplan(
            workspace=workspace,
            step=EccStep(name=StepEnum.POST_FLOORPLAN.value),
        )
        is post_ok
    )
    assert calls[4:] == [
        ("init_fp", str(floorplan_config)),
        ("run_fp",),
        ("destroy_fp",),
    ]
    expected["macro_placer"]["file_path"] = str(macro_location)
    assert json.loads(floorplan_config.read_text()) == expected
    expected_updates = [dict(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)]
    expected_updates.extend(
        dict(step_name=stage.value, state=StateEnum.Success if post_ok else StateEnum.Imcomplete)
        for stage in (
            EccSubFlowEnum.create_tracks,
            EccSubFlowEnum.place_io_pins,
            EccSubFlowEnum.tap_cell,
            EccSubFlowEnum.PDN,
        )
    )
    if post_ok:
        expected_updates.append(
            dict(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)
        )
        assert saved_steps == [StepEnum.PRE_FLOORPLAN.value, StepEnum.POST_FLOORPLAN.value]
        assert analyzed_steps == [StepEnum.POST_FLOORPLAN.value]
    else:
        assert saved_steps == [StepEnum.PRE_FLOORPLAN.value]
        assert not analyzed_steps
    assert subflow.updates == expected_updates


def test_create_db_engine_accepts_path_inputs_for_first_ecc_step(tmp_path, monkeypatch):
    design_def = tmp_path / "origin" / "gcd.def"
    design_def.parent.mkdir()
    design_def.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")

    workspace: Any = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(tech=tmp_path / "tech.lef", lefs=[tmp_path / "std.lef"]),
        config={
            "db": tmp_path / "config" / "db_ecc.json",
        },
    )
    step = EccStep(
        name="floorplan",
        input=StepInput(
            def_=design_def,
            verilog=tmp_path / "origin" / "gcd.v",
            db=None,
        ),
        data=EccData(dir=tmp_path / "floorplan_ecc" / "data"),
        feature=EccFeature(dir=tmp_path / "floorplan_ecc" / "feature"),
    )
    FakeEccModule.instances = []
    monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(ecc_runner, "EccDbModule", FakeEccModule)

    module: Any = ecc_runner.create_db_engine(workspace, step)

    assert module is FakeEccModule.instances[-1]
    assert ("read_def", str(design_def)) in module.calls


def test_create_db_engine_raises_and_closes_when_def_master_resolution_fails(tmp_path, monkeypatch):
    design_def = tmp_path / "origin" / "gcd.def"
    design_def.parent.mkdir()
    design_def.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")
    workspace: Any = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(tech=tmp_path / "tech.lef", lefs=[tmp_path / "std.lef"]),
        config={"db": tmp_path / "config" / "db_ecc.json"},
    )
    step = EccStep(
        name=SkippableStepEnum.TIMING_OPT.value,
        input=StepInput(def_=design_def, verilog=tmp_path / "origin" / "gcd.v", db=None),
        data=EccData(dir=tmp_path / "timing_optimization_sizer" / "data"),
        feature=EccFeature(dir=tmp_path / "timing_optimization_sizer" / "feature"),
    )
    FakeEccModule.instances = []
    monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(ecc_runner, "EccDbModule", FakeEccModule)

    def failing_read_def(self, path):
        self.calls.append(("read_def", path))
        return False

    monkeypatch.setattr(FakeEccModule, "read_def", failing_read_def)

    with pytest.raises(ecc_runner.EccDesignReadError, match="DEF input"):
        ecc_runner.create_db_engine(workspace, step)

    constructed = FakeEccModule.instances[-1]
    assert ("read_def", str(design_def)) in constructed.calls
    assert constructed.calls[-1] == ("close",)


def test_create_db_engine_raises_when_verilog_master_resolution_fails(tmp_path, monkeypatch):
    design_verilog = tmp_path / "origin" / "gcd.v"
    design_verilog.parent.mkdir()
    design_verilog.write_text("module gcd; endmodule\n")
    workspace: Any = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(tech=tmp_path / "tech.lef", lefs=[tmp_path / "std.lef"]),
        config={"db": tmp_path / "config" / "db_ecc.json"},
    )
    step = EccStep(
        name=StepEnum.FLOORPLAN.value,
        input=StepInput(verilog=design_verilog),
        data=EccData(dir=tmp_path / "floorplan_ecc" / "data"),
        feature=EccFeature(dir=tmp_path / "floorplan_ecc" / "feature"),
    )
    FakeEccModule.instances = []
    monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(ecc_runner, "EccDbModule", FakeEccModule)
    read_requests = []

    def fail_read_verilog(_module, **kwargs):
        read_requests.append(kwargs)
        return False

    monkeypatch.setattr(FakeEccModule, "read_verilog", fail_read_verilog)

    with pytest.raises(ecc_runner.EccDesignReadError, match="Verilog input"):
        ecc_runner.create_db_engine(workspace, step)

    assert read_requests == [
        {"verilog": str(design_verilog), "top_module": workspace.design.top_module}
    ]


def test_create_db_engine_without_input_db_does_not_retry_load_design(tmp_path, monkeypatch):
    design_def = tmp_path / "origin" / "gcd.def"
    design_def.parent.mkdir()
    design_def.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")

    workspace: Any = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(tech=tmp_path / "tech.lef", lefs=[tmp_path / "std.lef"]),
        config={"db": tmp_path / "config" / "db_ecc.json"},
        logger=Mock(),
    )
    step = EccStep(
        name=SkippableStepEnum.TIMING_OPT.value,
        input=StepInput(def_=design_def, db=None),
        data=EccData(dir=tmp_path / "timing_optimization_sizer" / "data"),
        feature=EccFeature(dir=tmp_path / "timing_optimization_sizer" / "feature"),
    )
    constructions = []
    monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: True)

    class ExplodingModule:
        def __init__(self):
            constructions.append(1)
            raise RuntimeError("native init failed")

    monkeypatch.setattr(ecc_runner, "EccDbModule", ExplodingModule)

    with pytest.raises(RuntimeError, match="native init failed"):
        ecc_runner.create_db_engine(workspace, step)

    assert constructions == [1]
    workspace.logger.warning.assert_not_called()


@pytest.mark.parametrize("invalid_config", ['{"output_sdf": 1}', '{"output_sdf":'])
def test_invalid_sta_config_keeps_synthesis_result(timing_workspace, invalid_config):
    workspace = timing_workspace
    workspace.logger = FakeLogger()
    workspace.pdk.sdc = workspace.directory / "custom.sdc"
    workspace.pdk.sdc.write_text("create_clock -period 10 [get_ports clk]\n")
    workspace.config["sta"].write_text(invalid_config)
    step = build_step(workspace, StepEnum.SYNTHESIS.value, input_def=None, input_verilog=None)
    build_step_space(step)
    assert step.output.verilog is not None
    netlist = "module gcd; endmodule\n"
    step.output.verilog.write_text(netlist)
    module = Mock(spec=ECCToolsModule)

    assert ecc_runner.run_sta_without_spef(workspace, step, module) is False
    module.run_timing.assert_not_called()
    assert step.output.verilog.read_text() == netlist
    [(warning, (error,))] = workspace.logger.warnings
    assert warning == "Post-synthesis STA failed; synthesis result is kept: %s"
    assert isinstance(error, ValueError)


@pytest.mark.parametrize(
    ("step_name", "native_method", "destroy", "substep"),
    [
        ("routing", "run_routing", None, EccSubFlowEnum.run_routing),
        ("drc", "run_drc", "destroy_drc", EccSubFlowEnum.run_DRC),
        ("lvs", "run_lvs", "destroy_lvs", EccSubFlowEnum.run_LVS),
        ("filler", "run_filler", "destroy_mj", EccSubFlowEnum.run_filler),
        ("pre_floorplan", "run_simple_fp", "destroy_fp", EccSubFlowEnum.init_floorplan),
        ("post_floorplan", "run_fp", "destroy_fp", EccSubFlowEnum.create_tracks),
    ],
)
@pytest.mark.parametrize("raises", [False, True])
def test_failed_native_run_marks_substep_incomplete(
    tmp_path, monkeypatch, step_name, native_method, destroy, substep, raises
):
    floorplan_config = tmp_path / "floorplan.json"
    floorplan_config.write_text(json.dumps({"macro_placer": {}}))
    workspace = Workspace(directory=tmp_path, config={"floorplan": floorplan_config})
    verilog = tmp_path / "input.v"
    verilog.touch()
    step = build_step(workspace, step_name, None, verilog)
    build_step_space(step)
    module = Mock()
    getattr(module, native_method).return_value = False
    save_data = Mock()
    monkeypatch.setattr(ecc_runner, "save_data", save_data)

    if raises:
        error = RuntimeError("native failure")
        getattr(module, native_method).side_effect = error
        with pytest.raises(RuntimeError) as failure:
            ecc_runner.run_step(workspace, step, module)
        assert failure.value is error
    else:
        assert ecc_runner.run_step(workspace, step, module) is False
    if destroy is not None:
        getattr(module, destroy).assert_called_once_with()
    states = {item["name"]: item["state"] for item in step.subflow.steps}
    assert states[substep.value] == StateEnum.Imcomplete
    save_data.assert_not_called()
