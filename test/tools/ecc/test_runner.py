"""ECC runner setup, floorplanning, and filler execution."""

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
    StepEnum,
    StepInput,
    Workspace,
)
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.module import ECCToolsModule
from test.tools.ecc.fakes import FakeLogger, FakeSubFlow, _fake_logger, _fake_subflow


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

    ecc_runner.run_analysis(workspace=workspace, step=step, subflow=_fake_subflow())

    assert metrics.call_count == expected_calls
    assert checklist.call_count == expected_calls
    assert checklist.return_value.check.call_count == expected_calls


def test_split_floorplan_runs_pre_and_post_phases_independently(monkeypatch, tmp_path):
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

        def run_fp(self):
            calls.append(("run_fp",))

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
    expected = deepcopy(original_config)
    expected["macro_placer"].pop("mode")
    original_config["macro_placer"].update(
        route_bottom_layer="MET1", route_top_layer="MET6", macro_placement_halo_explicit=True
    )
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

    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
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
    expected_simple = deepcopy(expected)
    expected_simple["macro_placer"].update(
        file_path="",
        adaptive_halo_spacing=True,
        dynamic_halo=True,
        sole_layer_blockage=True,
        macro_routing_halo=0.0,
        macro_placement_halo_explicit=True,
    )
    assert json.loads(simple_floorplan_config.read_text()) == expected_simple
    assert json.loads(floorplan_config.read_text()) == original_config

    assert ecc_runner.run_post_floorplan(
        workspace=workspace,
        step=EccStep(name=StepEnum.POST_FLOORPLAN.value),
    )
    assert calls[4:] == [
        ("init_fp", str(floorplan_config)),
        ("run_fp",),
        ("destroy_fp",),
    ]
    expected["macro_placer"]["file_path"] = str(macro_location)
    assert json.loads(floorplan_config.read_text()) == expected
    assert saved_steps == [StepEnum.PRE_FLOORPLAN.value, StepEnum.POST_FLOORPLAN.value]
    assert analyzed_steps == [StepEnum.POST_FLOORPLAN.value]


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
    monkeypatch.setattr(ecc_runner, "ECCToolsModule", FakeEccModule)

    module: Any = ecc_runner.create_db_engine(workspace, step)

    assert module is FakeEccModule.instances[-1]
    assert ("read_def", str(design_def)) in module.calls


def test_create_db_engine_uses_def_input_for_lvs_even_when_db_exists(tmp_path, monkeypatch):
    design_def = tmp_path / "origin" / "gcd.def"
    design_verilog = tmp_path / "origin" / "gcd.v"
    design_def.parent.mkdir(parents=True)
    design_def.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")
    design_verilog.write_text("module gcd; endmodule\n")

    workspace: Any = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(tech=tmp_path / "tech.lef", lefs=[tmp_path / "std.lef"]),
        config={
            "db": tmp_path / "config" / "db_ecc.json",
        },
    )
    step = EccStep(
        name=StepEnum.LVS.value,
        input=StepInput(
            def_=design_def,
            verilog=design_verilog,
            db=tmp_path / "input_db",
        ),
        data=EccData(dir=tmp_path / "lvs_ecc" / "data"),
        feature=EccFeature(dir=tmp_path / "lvs_ecc" / "feature"),
    )
    FakeEccModule.instances = []
    monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(ecc_runner, "ECCToolsModule", FakeEccModule)
    monkeypatch.setattr(FakeEccModule, "is_db_data_exists", lambda self, path: True)

    module: Any = ecc_runner.create_db_engine(workspace, step)

    assert module is FakeEccModule.instances[-1]
    assert not any(call[0] == "load_data" for call in module.calls)
    assert ("read_def", str(design_def)) in module.calls
    assert not any(call[0] == "read_lvs_verilog" for call in module.calls)


def test_create_db_engine_reads_replaced_step_input_despite_db(tmp_path, monkeypatch):
    step_def = tmp_path / "step" / "old.def"
    staging_def = tmp_path / "data" / "rt" / "placeopt.def.gz"
    staging_verilog = tmp_path / "data" / "rt" / "placeopt.v.gz"
    step_def.parent.mkdir()
    staging_def.parent.mkdir(parents=True)
    step_def.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")
    staging_def.write_text("VERSION 5.8 ;\nDESIGN gcd ;\nEND DESIGN\n")
    staging_verilog.write_text("module gcd; endmodule\n")

    workspace: Any = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(tech=tmp_path / "tech.lef", lefs=[tmp_path / "std.lef"]),
        config={"db": tmp_path / "config" / "db_ecc.json"},
    )
    step = EccStep(
        name=StepEnum.ROUTING.value,
        tool="placeopt",
        input=StepInput(
            def_=staging_def,
            verilog=staging_verilog,
            db=tmp_path / "input_db",
        ),
        data=EccData(dir=tmp_path / "routing_placeopt" / "data"),
        feature=EccFeature(dir=tmp_path / "routing_placeopt" / "feature"),
    )
    FakeEccModule.instances = []
    monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(ecc_runner, "ECCToolsModule", FakeEccModule)
    monkeypatch.setattr(FakeEccModule, "is_db_data_exists", lambda self, path: True)
    monkeypatch.setattr(FakeEccModule, "load_data", lambda self, path: True)

    module: Any = ecc_runner.create_db_engine(workspace, step)

    assert module is FakeEccModule.instances[-1]
    assert not any(call[0] == "is_db_data_exists" for call in module.calls)
    assert not any(call[0] == "load_data" for call in module.calls)
    assert ("read_def", str(staging_def)) in module.calls
    assert not any(call[0] == "read_def" and call[1] == str(step_def) for call in module.calls)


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
        name=StepEnum.ROUTING.value,
        tool="placeopt",
        input=StepInput(def_=design_def, verilog=tmp_path / "origin" / "gcd.v", db=None),
        data=EccData(dir=tmp_path / "routing_placeopt" / "data"),
        feature=EccFeature(dir=tmp_path / "routing_placeopt" / "feature"),
    )
    FakeEccModule.instances = []
    monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(ecc_runner, "ECCToolsModule", FakeEccModule)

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
    monkeypatch.setattr(ecc_runner, "ECCToolsModule", FakeEccModule)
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
        logger=_fake_logger(),
    )
    step = EccStep(
        name=StepEnum.ROUTING.value,
        tool="placeopt",
        input=StepInput(def_=design_def, db=None),
        data=EccData(dir=tmp_path / "routing_placeopt" / "data"),
        feature=EccFeature(dir=tmp_path / "routing_placeopt" / "feature"),
    )
    constructions = []
    monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: True)

    class ExplodingModule:
        def __init__(self):
            constructions.append(1)
            raise RuntimeError("native init failed")

    monkeypatch.setattr(ecc_runner, "ECCToolsModule", ExplodingModule)

    with pytest.raises(RuntimeError, match="native init failed"):
        ecc_runner.create_db_engine(workspace, step)

    assert constructions == [1]
    assert workspace.logger.warnings == []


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


def test_run_filler_uses_mj_lifecycle(tmp_path, monkeypatch):
    class FakeFillerModule:
        def __init__(self):
            self.calls = []

        def init_mj(self, output_dir):
            self.calls.append(("init_mj", output_dir))

        def run_filler(self, config):
            self.calls.append(("run_filler", config))

        def repair_antenna(self, **_kwargs):
            self.calls.append(("repair_antenna",))
            return True

        def destroy_mj(self):
            self.calls.append(("destroy_mj",))

        def gds_save(self, **kwargs):
            self.calls.append(("gds_save", kwargs))

    filler_config = tmp_path / "config" / "filler_ecc.json"
    filler_data_dir = tmp_path / "filler_ecc" / "data" / "mj"
    workspace = Workspace(directory=tmp_path, config={StepEnum.FILLER.value: filler_config})
    step = EccStep(
        name=StepEnum.FILLER.value,
        data=EccData(steps={StepEnum.FILLER.value: filler_data_dir}),
    )
    module = FakeFillerModule()

    def save_data(**_kwargs):
        module.calls.append(("save_data",))
        return True

    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kwargs: module)
    monkeypatch.setattr(ecc_runner, "save_data", save_data)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **_kwargs: None)

    assert ecc_runner.run_filler(workspace, step) is True
    assert module.calls == [
        ("init_mj", filler_data_dir),
        ("repair_antenna",),
        ("run_filler", filler_config),
        ("destroy_mj",),
        (
            "gds_save",
            {
                "output_path": step.output.gds or "",
                "layer_map_path": workspace.pdk.mapping_file or "",
            },
        ),
        ("save_data",),
    ]


def test_run_filler_captures_clock_tree_before_snapshot(tmp_path, monkeypatch):
    class FakeFillerModule:
        def __init__(self):
            self.calls = []

        def init_mj(self, output_dir):
            self.calls.append(("init_mj", output_dir))

        def run_filler(self, config):
            self.calls.append(("run_filler", config))

        def repair_antenna(self, **_kwargs):
            self.calls.append(("repair_antenna",))
            return True

        def destroy_mj(self):
            self.calls.append(("destroy_mj",))

        def gds_save(self, **kwargs):
            self.calls.append(("gds_save", kwargs))

    filler_config = tmp_path / "config" / "filler_ecc.json"
    filler_data_dir = tmp_path / "filler_ecc" / "data" / "mj"
    workspace = Workspace(
        directory=tmp_path,
        logger=_fake_logger(),
        parameters=Parameters(
            path=tmp_path / "home" / "params.toml",
            data={"geometry": {"clock_tree": True}},
        ),
        config={StepEnum.FILLER.value: filler_config},
    )
    step = EccStep(
        name=StepEnum.FILLER.value,
        data=EccData(steps={StepEnum.FILLER.value: filler_data_dir}),
    )
    module = FakeFillerModule()
    graph = {"stage": "filler", "clocks": []}
    saved = {}

    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kwargs: module)
    monkeypatch.setattr(ecc_runner, "capture_filler_clock_tree", lambda *_args: graph)

    def save_data(**kwargs):
        saved.update(kwargs)
        return True

    monkeypatch.setattr(ecc_runner, "save_data", save_data)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **_kwargs: None)

    assert ecc_runner.run_filler(workspace, step) is True
    assert saved["clock_tree_graph"] is graph


def test_run_filler_keeps_topology_when_clock_tree_capture_fails(tmp_path, monkeypatch):
    class FakeFillerModule:
        def init_mj(self, output_dir):
            return None

        def run_filler(self, config):
            return None

        def repair_antenna(self, **_kwargs):
            return True

        def destroy_mj(self):
            return None

        def gds_save(self, **kwargs):
            return None

    logger: Any = FakeLogger()
    workspace = Workspace(
        directory=tmp_path,
        logger=logger,
        parameters=Parameters(
            path=tmp_path / "home" / "params.toml",
            data={"geometry": {"clock_tree": True}},
        ),
        config={StepEnum.FILLER.value: tmp_path / "config" / "filler_ecc.json"},
    )
    step = EccStep(
        name=StepEnum.FILLER.value,
        data=EccData(steps={StepEnum.FILLER.value: tmp_path / "filler_ecc" / "data" / "mj"}),
    )
    saved = {}

    def fail_capture(*_args):
        raise RuntimeError("no TYPICAL SPEF")

    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **_kwargs: FakeFillerModule())
    monkeypatch.setattr(ecc_runner, "capture_filler_clock_tree", fail_capture)

    def save_data(**kwargs):
        saved.update(kwargs)
        return True

    monkeypatch.setattr(ecc_runner, "save_data", save_data)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **_kwargs: None)

    assert ecc_runner.run_filler(workspace, step) is True
    assert saved["clock_tree_graph"] is None
    assert logger.warnings
    assert "topology only" in logger.warnings[0][0]
