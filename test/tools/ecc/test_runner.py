import json
import re
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

import pytest

from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE
from chipcompiler.data import (
    PDK,
    EccData,
    EccFeature,
    EccOutput,
    EccReport,
    EccStep,
    OriginDesign,
    Parameters,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    StepInput,
    Workspace,
)
from chipcompiler.data.types import AnalysisData
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc import spef_io
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.checklist import EccRcxChecklist
from chipcompiler.tools.ecc.metrics import build_metrics_cts
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from test.tools.ecc.sta_requests import sta_step_with_request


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


class FakeSynthesisStaModule:
    def __init__(self):
        self.calls = []

    def init_config(self, **kwargs):
        self.calls.append(("init_config", kwargs))

    def init_techlef(self, path):
        self.calls.append(("init_techlef", path))

    def init_lefs(self, paths):
        self.calls.append(("init_lefs", paths))

    def read_verilog(self, **kwargs):
        self.calls.append(("read_verilog", kwargs))

    def run_timing(self, **kwargs):
        self.calls.append(("run_timing", kwargs))

    def feature_sammry(self, json_path):
        json_path.write_text(json.dumps({"Instances": {"iopads": {"num": 0}}}))
        return True


def _fake_logger() -> Any:
    return FakeLogger()


def _fake_subflow() -> Any:
    return FakeSubFlow()


class FakeLogger:
    def __init__(self):
        self.infos = []
        self.warnings = []
        self.errors = []

    def info(self, message, *args):
        self.infos.append((message, args))

    def warning(self, message, *args):
        self.warnings.append((message, args))

    def error(self, message, *args):
        self.errors.append((message, args))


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
    expected["macro_placer"]["file_path"] = ""
    assert json.loads(simple_floorplan_config.read_text()) == expected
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


class FakeRcxModule:
    def __init__(self, *, init_ok=True, run_ok=True):
        self.calls = []
        self.init_ok = init_ok
        self.run_ok = run_ok

    def update_step_paths(self, **kwargs):
        self.calls.append(("update_step_paths", kwargs))

    def init_rcx(self, **kwargs):
        self.calls.append(("init_rcx", kwargs))
        return self.init_ok

    def run_rcx(self):
        self.calls.append(("run_rcx",))
        return self.run_ok

    def destroy_rcx(self):
        self.calls.append(("destroy_rcx",))


class SnapshotSaveEccModule:
    def __init__(self, *, write_snapshot: bool):
        self.write_snapshot = write_snapshot
        self.geometry_output = None
        self.geometry_includes_drc = None
        self.geometry_thumbnail = None
        self.clock_tree_stage = None
        self.geometry_clock_tree_graph = None

    def def_save(self, **_kwargs):
        return True

    def verilog_save(self, **_kwargs):
        return True

    def save_data(self, **_kwargs):
        return True

    def geometry_snapshot_save(
        self,
        output_dir,
        *,
        include_drc=False,
        thumbnail_path=None,
        clock_tree_stage=None,
        clock_tree_graph=None,
    ):
        self.geometry_output = output_dir
        self.geometry_includes_drc = include_drc
        self.geometry_thumbnail = thumbnail_path
        self.clock_tree_stage = clock_tree_stage
        self.geometry_clock_tree_graph = clock_tree_graph
        if not self.write_snapshot:
            return False
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        (Path(output_dir) / "geometry.manifest").write_text("schema=ecc.geometry.v1\n")
        return True

    def feature_sammry(self, **_kwargs):
        return True

    def report_summary(self, **_kwargs):
        return True


def _snapshot_module(**kwargs: Any) -> Any:
    return SnapshotSaveEccModule(**kwargs)


class FakeCtsModule(SnapshotSaveEccModule):
    def __init__(self, timing_quality, *, run_ok=True):
        super().__init__(write_snapshot=True)
        self.calls = []
        self.timing_quality = timing_quality
        self.run_ok = run_ok

    def run_cts(self, **kwargs):
        self.calls.append(("run_cts", kwargs))
        return self.run_ok

    def update_step_paths(self, **kwargs):
        self.calls.append(("update_step_paths", kwargs))

    def update_sta_data_config(self, **kwargs):
        self.calls.append(("update_sta_data_config", kwargs))

    def report_cts(self, **kwargs):
        self.calls.append(("report_cts", kwargs))

    def feature_cts_map(self, **kwargs):
        self.calls.append(("feature_cts_map", kwargs))

    def feature_cts_timing(self):
        self.calls.append(("feature_cts_timing", {}))
        return self.timing_quality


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
    staging_def = tmp_path / "data" / "to" / "sizer.def.gz"
    staging_verilog = tmp_path / "data" / "to" / "sizer.v.gz"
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
        name=SkippableStepEnum.TIMING_OPT.value,
        input=StepInput(
            def_=staging_def,
            verilog=staging_verilog,
            db=tmp_path / "input_db",
        ),
        data=EccData(dir=tmp_path / "timing_optimization_sizer" / "data"),
        feature=EccFeature(dir=tmp_path / "timing_optimization_sizer" / "feature"),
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
        name=SkippableStepEnum.TIMING_OPT.value,
        input=StepInput(def_=design_def, verilog=tmp_path / "origin" / "gcd.v", db=None),
        data=EccData(dir=tmp_path / "timing_optimization_sizer" / "data"),
        feature=EccFeature(dir=tmp_path / "timing_optimization_sizer" / "feature"),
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

    monkeypatch.setattr(ecc_runner, "ECCToolsModule", ExplodingModule)

    with pytest.raises(RuntimeError, match="native init failed"):
        ecc_runner.create_db_engine(workspace, step)

    assert constructions == [1]
    assert workspace.logger.warnings == []


@pytest.fixture
def cts_workspace(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        config={StepEnum.CTS.value: tmp_path / "config" / "cts.json"},
        logger=_fake_logger(),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.CTS.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    return workspace, step


def test_run_cts_merges_structured_timing_into_step_feature(cts_workspace, monkeypatch):
    workspace, step = cts_workspace
    workspace.parameters.data["geometry"] = {"clock_tree": True}
    assert step.feature.step is not None
    native_summary = {"buffer_num": 3, "max_level_of_clock_tree": 2, "buffer_area": 5.0}
    timing_quality = {
        "schema_version": 1,
        "analysis_stage": "cts_fast_sta_post_optimization",
        "availability": "available",
        "clock_count": 1,
        "clocks": [
            {
                "clock": "clk",
                "sink_count": 10,
                "target_skew_ns": 0.08,
                "initial_skew_ns": 0.05,
                "optimized_skew_ns": 0.04,
                "min_insertion_latency_ns": 0.12,
                "max_insertion_latency_ns": 0.28,
                "mean_insertion_latency_ns": 0.2,
                "target_met": True,
            }
        ],
        "worst_optimized_skew_ns": 0.04,
        "worst_max_insertion_latency_ns": 0.28,
        "target_unmet_count": 0,
    }
    module: Any = FakeCtsModule(timing_quality)
    graph = {"clocks": [{"name": "clk"}]}
    module.clock_tree_graph = Mock(return_value=graph)

    def feature_step(step, json_path):
        module.calls.append(("feature_step", {}))
        json_path.write_text(json.dumps({step: native_summary}), encoding="utf-8")
        return True

    module.feature_step = feature_step
    analysis = Mock()
    monkeypatch.setattr(ecc_runner, "run_analysis", analysis)

    assert ecc_runner.run_cts(workspace, step, module) is True

    feature = json.loads(step.feature.step.read_text(encoding="utf-8"))
    assert feature == {"cts": {**native_summary, "timing_quality": timing_quality}}
    assert module.geometry_clock_tree_graph is graph
    metrics = build_metrics_cts(workspace, step)
    assert metrics is not None
    expected_metrics = {
        "cts_worst_optimized_skew_ns": 0.04,
        "cts_worst_max_insertion_latency_ns": 0.28,
        "cts_skew_target_unmet_count": 0,
    }
    assert {key: metrics.data[key] for key in expected_metrics} == expected_metrics
    assert [call[0] for call in module.calls] == [
        "update_step_paths",
        "update_sta_data_config",
        "run_cts",
        "report_cts",
        "feature_cts_map",
        "feature_cts_timing",
        "feature_step",
    ]
    states = {stage["name"]: stage["state"] for stage in step.subflow.steps}
    assert states[EccSubFlowEnum.save_data.value] == StateEnum.Success.value
    analysis.assert_called_once()


@pytest.mark.parametrize("feature_result", [False, None])
def test_save_data_checks_feature_step_result(cts_workspace, feature_result):
    workspace, step = cts_workspace
    module: Any = SnapshotSaveEccModule(write_snapshot=True)
    module.feature_step = Mock(return_value=feature_result)

    assert ecc_runner.save_data(workspace, step, module) is (feature_result is None)

    module.feature_step.assert_called_once_with(step=step.name, json_path=step.feature.step)
    errors = [message % args for message, args in workspace.logger.errors]
    assert errors == (["Failed to write step feature for cts"] if feature_result is False else [])


@pytest.mark.parametrize(
    "failed_export,message",
    [
        ("def_save", "Failed to write DEF for %s"),
        ("netlist_save", "Failed to write Verilog for %s"),
        ("feature_summary", "Failed to write database feature summary for %s"),
        ("report_db", "Failed to write database report for %s"),
    ],
)
def test_save_data_stops_before_reading_stale_summary(
    cts_workspace, monkeypatch, failed_export, message
):
    workspace, step = cts_workspace
    parameters = deepcopy(workspace.parameters.data)
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = Mock()
    export = getattr(module.ecc, failed_export)
    export.return_value = False
    monkeypatch.setattr(
        module,
        "geometry_snapshot_save",
        SnapshotSaveEccModule(write_snapshot=True).geometry_snapshot_save,
    )
    read_summary = Mock(return_value={"Design Layout": {"core_area": 2400}})
    monkeypatch.setattr(ecc_runner, "json_read", read_summary)

    assert ecc_runner.save_data(workspace, step, module) is False

    export.assert_called_once()
    read_summary.assert_not_called()
    assert workspace.parameters.data == parameters
    assert workspace.logger.errors == [(message, ("cts",))]


@pytest.mark.parametrize("raises", [False, True], ids=["false", "exception"])
def test_save_data_preserves_parameters_on_persistence_failure(cts_workspace, monkeypatch, raises):
    workspace, step = cts_workspace
    original = {"core": {"area": 100, "margin": [2, 3]}}
    workspace.parameters.data = deepcopy(original)
    workspace.parameters.path = workspace.directory / "home" / "params.toml"
    module = _snapshot_module(write_snapshot=True)
    monkeypatch.setattr(
        ecc_runner, "json_read", Mock(return_value={"Design Layout": {"core_area": 2400}})
    )

    def fail_save(parameters):
        assert parameters.path == workspace.parameters.path
        assert parameters.data["core"]["area"] == 2400
        assert workspace.parameters.data == original
        if raises:
            raise OSError("parameter write failed")
        return False

    persist = Mock(side_effect=fail_save)
    monkeypatch.setattr("chipcompiler.data.parameter.save_parameter", persist)

    if raises:
        with pytest.raises(OSError, match="parameter write failed"):
            ecc_runner.save_data(workspace, step, module, feature_step=False)
    else:
        assert ecc_runner.save_data(workspace, step, module, feature_step=False) is False

    persist.assert_called_once()
    assert workspace.parameters.data == original


@pytest.mark.parametrize("feature_ok", [False, True], ids=["native-feature", "timing-facts"])
def test_run_cts_stops_on_save_failure(cts_workspace, monkeypatch, feature_ok):
    workspace, step = cts_workspace
    timing_quality = {"availability": "available"}
    module: Any = FakeCtsModule(timing_quality)
    module.feature_step = Mock(return_value=feature_ok)
    module.report_summary = Mock(return_value=True)

    def fail_timing_save(*_args):
        module.report_summary.assert_called_once_with(path=step.report.db)
        return False

    save_timing = Mock(side_effect=fail_timing_save)
    analysis = Mock()
    monkeypatch.setattr(ecc_runner, "save_cts_timing_feature_facts", save_timing)
    monkeypatch.setattr(ecc_runner, "run_analysis", analysis)

    assert ecc_runner.run_cts(workspace, step, module) is False

    if feature_ok:
        save_timing.assert_called_once_with(step, timing_quality)
        error = "Failed to persist CTS timing feature facts"
    else:
        save_timing.assert_not_called()
        error = "Failed to write step feature for cts"
    module.feature_step.assert_called_once_with(step=step.name, json_path=step.feature.step)
    analysis.assert_not_called()
    states = {stage["name"]: stage["state"] for stage in step.subflow.steps}
    assert states[EccSubFlowEnum.run_CTS.value] == StateEnum.Success.value
    assert states[EccSubFlowEnum.save_data.value] == StateEnum.Imcomplete.value
    assert [message % args for message, args in workspace.logger.errors] == [error]


@pytest.mark.parametrize("failing_save", ["save_data", "save_cts_timing_feature_facts"])
def test_run_cts_marks_save_incomplete_on_exception(cts_workspace, monkeypatch, failing_save):
    workspace, step = cts_workspace
    module: Any = FakeCtsModule({"availability": "available"})
    error = OSError("CTS persistence failed")
    save = Mock(return_value=True)
    save_timing = Mock(return_value=True)
    analysis = Mock()
    monkeypatch.setattr(ecc_runner, "save_data", save)
    monkeypatch.setattr(ecc_runner, "save_cts_timing_feature_facts", save_timing)
    monkeypatch.setattr(ecc_runner, "run_analysis", analysis)
    getattr(ecc_runner, failing_save).side_effect = error

    with pytest.raises(OSError, match="CTS persistence failed") as raised:
        ecc_runner.run_cts(workspace, step, module)

    assert raised.value is error
    save.assert_called_once()
    assert save_timing.call_args_list == (
        [call(step, module.timing_quality)] if failing_save != "save_data" else []
    )
    states = {stage["name"]: stage["state"] for stage in step.subflow.steps}
    assert states[EccSubFlowEnum.run_CTS.value] == StateEnum.Success.value
    assert states[EccSubFlowEnum.save_data.value] == StateEnum.Imcomplete.value
    analysis.assert_not_called()


@pytest.mark.parametrize("raises", [False, True], ids=["returns-false", "raises"])
def test_run_cts_stops_when_synthesis_fails(cts_workspace, monkeypatch, raises):
    workspace, step = cts_workspace
    module: Any = FakeCtsModule({}, run_ok=False)
    save, analysis, recover = Mock(), Mock(), Mock()
    monkeypatch.setattr(ecc_runner, "save_data", save)
    monkeypatch.setattr(ecc_runner, "run_analysis", analysis)
    monkeypatch.setattr(ecc_runner, "_save_geometry_snapshot", recover)

    if raises:
        error = RuntimeError("CTS synthesis failed")
        module.run_cts = Mock(side_effect=error)
        with pytest.raises(RuntimeError, match="CTS synthesis failed") as raised:
            ecc_runner.run_cts(workspace, step, module)
        assert raised.value is error
    else:
        assert ecc_runner.run_cts(workspace, step, module) is False

    assert [(stage["name"], stage["state"]) for stage in step.subflow.steps] == [
        ("load data", "Success"),
        ("run CTS", "Incomplete"),
        ("save data", "Unstart"),
        ("analysis", "Unstart"),
    ]
    save.assert_not_called()
    analysis.assert_not_called()
    recover.assert_not_called()


@pytest.mark.parametrize("error", [None, RuntimeError("Native timing configuration failed")])
def test_run_cts_stops_when_timing_configuration_fails(cts_workspace, monkeypatch, error):
    workspace, step = cts_workspace
    module = Mock(spec=ECCToolsModule)
    binding = ECCToolsModule.__new__(ECCToolsModule)
    binding.ecc = Mock()
    binding.ecc.db_init = Mock(return_value=False, side_effect=error)
    module.update_sta_data_config = binding.update_sta_data_config
    save, analysis, recover = Mock(), Mock(), Mock()
    monkeypatch.setattr(ecc_runner, "save_data", save)
    monkeypatch.setattr(ecc_runner, "run_analysis", analysis)
    monkeypatch.setattr(ecc_runner, "_save_geometry_snapshot", recover)

    if error is None:
        assert ecc_runner.run_cts(workspace, step, module) is False
    else:
        with pytest.raises(RuntimeError, match="Native timing configuration failed") as raised:
            ecc_runner.run_cts(workspace, step, module)
        assert raised.value is error

    binding.ecc.db_init.assert_called_once()
    module.run_cts.assert_not_called()
    recover.assert_not_called()
    save.assert_not_called()
    analysis.assert_not_called()
    assert step.subflow.path is not None
    stages = json.loads(step.subflow.path.read_text())["steps"]
    assert [(stage["name"], stage["state"]) for stage in stages] == [
        ("load data", "Success"),
        ("run CTS", "Incomplete"),
        ("save data", "Unstart"),
        ("analysis", "Unstart"),
    ]


@pytest.mark.parametrize("capture", [False, True])
def test_run_cts_recovers_geometry_after_export_failure(cts_workspace, monkeypatch, capture):
    workspace, step = cts_workspace
    if capture:
        workspace.parameters.data["geometry"] = {"snapshot": True, "clock_tree": True}
    module: Any = FakeCtsModule({})
    module.cts_last_status = Mock(return_value={"code": "ok"})
    module.clock_tree_graph = Mock(return_value={"clocks": [{"name": "clk"}]})
    module.report_cts = Mock(return_value=False)
    recover = Mock(wraps=ecc_runner._save_geometry_snapshot)
    save = Mock()
    analysis = Mock()
    monkeypatch.setattr(ecc_runner, "_save_geometry_snapshot", recover)
    monkeypatch.setattr(ecc_runner, "save_data", save)
    monkeypatch.setattr(ecc_runner, "run_analysis", analysis)

    assert ecc_runner.run_cts(workspace, step, module) is False

    assert module.clock_tree_graph.call_count == int(capture)
    recover.assert_called_once_with(workspace, step, module, clock_tree_graph=None)
    assert module.geometry_clock_tree_graph is None
    assert module.clock_tree_stage == ("cts" if capture else None)
    assert step.output.geometry_manifest is not None
    assert step.output.geometry_manifest.is_file()
    states = {stage["name"]: stage["state"] for stage in step.subflow.steps}
    assert states[EccSubFlowEnum.run_CTS.value] == StateEnum.Imcomplete.value
    assert states[EccSubFlowEnum.save_data.value] == StateEnum.Unstart.value
    save.assert_not_called()
    analysis.assert_not_called()


def test_run_cts_saves_zero_clock_no_op_without_timing_facts(cts_workspace, monkeypatch):
    workspace, step = cts_workspace
    module: Any = FakeCtsModule(
        timing_quality={"availability": "no_clocks", "clock_count": 0, "clocks": []}
    )
    module.feature_step = Mock(return_value=True)
    module.cts_last_status = Mock(return_value={"code": "no_op"})
    module.clock_tree_graph = Mock(return_value={"clocks": []})
    save = Mock(wraps=ecc_runner.save_data)
    save_timing = Mock()
    analysis = Mock()
    monkeypatch.setattr(ecc_runner, "save_data", save)
    monkeypatch.setattr(ecc_runner, "save_cts_timing_feature_facts", save_timing)
    monkeypatch.setattr(ecc_runner, "run_analysis", analysis)

    assert ecc_runner.run_cts(workspace, step, module) is True

    states = {stage["name"]: stage["state"] for stage in step.subflow.steps}
    assert states[EccSubFlowEnum.run_CTS.value] == StateEnum.Success.value
    assert states[EccSubFlowEnum.save_data.value] == StateEnum.Success.value
    save.assert_called_once_with(
        workspace=workspace, step=step, ecc_module=module, clock_tree_graph=None
    )
    save_timing.assert_not_called()
    analysis.assert_called_once()


def test_run_sta_without_spef_reads_netlist_and_writes_to_step_report_and_feature(
    tmp_path, monkeypatch
):
    netlist = tmp_path / "output" / "gcd.v"
    techlef = tmp_path / "pdk" / "tech.lef"
    lef = tmp_path / "pdk" / "std.lef"
    liberty = tmp_path / "pdk" / "std.lib"
    sdc = tmp_path / "gcd.sdc"
    for path in (netlist, techlef, lef, liberty, sdc):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    sdc.write_text(SDC_INPUT_TEMPLATE)

    logger: Any = FakeLogger()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(name="ics55", version="v2", tech=techlef, lefs=[lef], libs=[liberty]),
        config={
            "db": tmp_path / "config" / "db.json",
            StepEnum.STA.value: tmp_path / "config" / "sta_ecc.json",
        },
        logger=logger,
    )
    workspace.parameters.data.update(SdcInputs.from_file(sdc).parameters())
    generate_timing_scripts(workspace)
    step = EccStep(
        output=EccOutput(verilog=netlist),
        name=StepEnum.SYNTHESIS.value,
        data=EccData(dir=tmp_path / "synthesis_yosys" / "data"),
        feature=EccFeature(dir=tmp_path / "synthesis_yosys" / "feature"),
        report=EccReport(dir=tmp_path / "synthesis_yosys" / "report"),
    )
    assert step.data.dir is not None
    module = FakeSynthesisStaModule()
    monkeypatch.setattr(ecc_runner, "ECCToolsModule", lambda: module)

    assert ecc_runner.run_sta_without_spef(workspace, step) is True

    assert step.feature.dir is not None
    assert step.report.dir is not None
    assert module.calls == [
        (
            "init_config",
            {
                "db_config": workspace.config["db"],
                "output_dir": step.data.dir,
                "feature_dir": step.feature.dir,
            },
        ),
        ("init_techlef", techlef),
        ("init_lefs", [lef]),
        ("read_verilog", {"verilog": netlist, "top_module": "gcd"}),
        (
            "run_timing",
            {
                "config": str(workspace.config[StepEnum.STA.value]),
                "work_dir": step.data.dir / "sta",
                "report_dir": step.report.dir / "post_synthesis",
                "feature_dir": step.feature.dir / "post_synthesis",
                "lib_paths": [liberty],
                "sdc_path": workspace.directory / "origin/pre_CTS/TYP_25_TYPICAL.tcl",
                "output_sdf": True,
                "max_paths": 1000,
                "corner": "post_synthesis",
            },
        ),
    ]
    assert (step.data.dir / "sta").is_dir()
    assert logger.warnings == []


def test_run_sta_without_spef_warns_when_sdc_is_missing(tmp_path):
    netlist = tmp_path / "output" / "gcd.v"
    liberty = tmp_path / "pdk" / "std.lib"
    for path in (netlist, liberty):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    logger: Any = FakeLogger()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(libs=[liberty], sdc=tmp_path / "missing.sdc"),
        logger=logger,
    )
    step = EccStep(
        output=EccOutput(verilog=netlist),
        data=EccData(dir=tmp_path / "synthesis_yosys" / "data"),
        report=EccReport(dir=tmp_path / "synthesis_yosys" / "report"),
    )

    assert ecc_runner.run_sta_without_spef(workspace, step) is False
    assert logger.warnings[0][0] == "Post-synthesis STA failed; synthesis result is kept: %s"


def test_run_sta_without_spef_removes_stale_power_report_on_failure(tmp_path):
    netlist = tmp_path / "output" / "gcd.v"
    liberty = tmp_path / "pdk" / "std.lib"
    stale_reports = [
        tmp_path / "synthesis_yosys" / "feature" / "post_synthesis" / "power_summary.json",
        tmp_path / "synthesis_yosys" / "report" / "post_synthesis" / "power.rpt",
    ]
    for path in (netlist, liberty, *stale_reports):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    logger: Any = FakeLogger()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(libs=[liberty], sdc=tmp_path / "missing.sdc"),
        logger=logger,
    )
    step = EccStep(
        output=EccOutput(verilog=netlist),
        data=EccData(dir=tmp_path / "synthesis_yosys" / "data"),
        feature=EccFeature(dir=tmp_path / "synthesis_yosys" / "feature"),
        report=EccReport(dir=tmp_path / "synthesis_yosys" / "report"),
    )

    assert ecc_runner.run_sta_without_spef(workspace, step) is False
    assert not any(path.exists() for path in stale_reports)


def _make_rcx_step(tmp_path):
    return EccStep(
        name=StepEnum.RCX.value,
        data=EccData(dir=tmp_path / "rcx_ecc" / "data"),
        output=EccOutput(dir=tmp_path / "rcx_ecc" / "output"),
    )


def test_run_rcx_propagates_init_failure(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    module: Any = FakeRcxModule(init_ok=False)
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    assert [call for call in module.calls if call[0] == "init_rcx"] == [
        ("init_rcx", {"config": ""})
    ]
    call_names = [call[0] for call in module.calls]
    assert "init_rcx" in call_names
    assert "run_rcx" not in call_names
    assert call_names.count("destroy_rcx") == 1
    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Imcomplete,
    } in sub_flow.updates


def test_run_rcx_propagates_native_run_failure(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    module: Any = FakeRcxModule(run_ok=False)
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    call_names = [call[0] for call in module.calls]
    assert "init_rcx" in call_names
    assert "run_rcx" in call_names
    assert call_names.count("destroy_rcx") == 1
    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Imcomplete,
    } in sub_flow.updates


def test_run_rcx_publishes_fresh_spef_and_releases_extractor_once(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    spef_writer = tmp_path / "rcx_ecc" / "data" / "spef_writer"
    spef_writer.mkdir(parents=True)
    module: Any = FakeRcxModule()

    def run_native_extraction():
        module.calls.append(("run_rcx",))
        (spef_writer / "gcd_Cworst_125C.spef").write_text("*SPEF\n", encoding="utf-8")
        return True

    module.run_rcx = run_native_extraction
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)
    monkeypatch.setattr(ecc_runner, "save_data", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "save_rcx_spef_feature_facts", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kwargs: None)

    assert ecc_runner.run_rcx(workspace, step, module) is True

    published = tmp_path / "rcx_ecc" / "output" / "gcd_Cworst_125C.spef"
    assert published.read_text(encoding="utf-8") == "*SPEF\n"
    assert step.output.spef == [published]
    call_names = [call[0] for call in module.calls]
    assert call_names.count("destroy_rcx") == 1
    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Success,
    } in sub_flow.updates


@pytest.mark.parametrize("failure", ["extraction", "publication"])
def test_rcx_rerun_keeps_published_set_after_native_data_wipe(tmp_path, monkeypatch, failure):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    assert step.data.dir and step.output.dir
    data_dir = step.data.dir
    writer = data_dir / "spef_writer"
    writer.mkdir(parents=True)
    source = writer / "gcd_best.spef"
    content = b"*SPEF header\n*C_UNIT 1 FF\n*R_UNIT 1 OHM\n"
    source.write_bytes(content)
    electrical = spef_io.read_spef_electrical_summary(source)
    assert electrical is not None
    entry = {
        "file": source.name,
        "stem": source.stem,
        "corner": "best",
        "size_bytes": len(content),
        "compressed": False,
        **electrical,
    }
    summary = json.dumps({"schema_version": 1, "design": "gcd", "corners": [entry]})
    staged = writer / "rcx_summary.json"
    staged.write_text(summary)
    assert ecc_runner.copy_rcx_spef_outputs(workspace, step)

    def init_rcx(**kwargs):
        shutil.rmtree(data_dir)
        writer.mkdir(parents=True)
        return True

    def run_rcx():
        source.write_bytes(b"truncated")
        staged.write_text(summary)
        return failure != "extraction"

    module: Any = FakeRcxModule()
    module.init_rcx = init_rcx
    module.run_rcx = run_rcx
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: _fake_subflow())
    assert not ecc_runner.run_rcx(workspace, step, module)
    assert (step.output.dir / source.name).read_bytes() == content
    assert (step.output.dir.parent / "feature/rcx_summary.json").read_text() == summary


def test_run_rcx_wipes_stale_spef_and_fails_when_extraction_produces_nothing(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    spef_writer = tmp_path / "rcx_ecc" / "data" / "spef_writer"
    spef_writer.mkdir(parents=True)
    stale_summary = spef_writer / "rcx_summary.json"
    stale_summary.write_text("stale summary")
    stale_spef = spef_writer / "stale.spef"
    stale_spef.write_text("*SPEF\nstale\n", encoding="utf-8")
    module: Any = FakeRcxModule()
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    assert not stale_spef.exists()
    assert not stale_summary.exists()
    assert not (tmp_path / "rcx_ecc" / "output" / "stale.spef").exists()
    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Imcomplete,
    } in sub_flow.updates


def test_run_rcx_fails_when_spef_writer_dir_is_missing(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, logger=_fake_logger())
    step = _make_rcx_step(tmp_path)
    module: Any = FakeRcxModule()
    sub_flow = _fake_subflow()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", lambda **kwargs: sub_flow)

    assert ecc_runner.run_rcx(workspace, step, module) is False

    assert {
        "step_name": EccSubFlowEnum.run_rcx.value,
        "state": StateEnum.Imcomplete,
    } in sub_flow.updates


@pytest.mark.parametrize("generated_sdc", [False, True])
@pytest.mark.parametrize("io_cell_count", [0, 1])
def test_run_sta_uses_matched_report_and_feature_corner_directories(
    tmp_path, monkeypatch, generated_sdc, io_cell_count
):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    max_lib = tmp_path / "pdk" / "max.lib"
    min_lib = tmp_path / "pdk" / "min.lib"
    early_macro_lib = tmp_path / "pdk" / "macro_early.lib"
    sdc = tmp_path / "pdk" / "gcd.sdc"
    spef_root = tmp_path / "rcx_ecc" / "output"
    for path in (
        max_lib,
        min_lib,
        early_macro_lib,
        sdc,
        spef_root / "gcd_RCworst_125C.spef",
        spef_root / "gcd_Cbest_m40C.spef",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    sdc.write_text("create_clock -name CORE -period 7.5 [get_ports clk]\n")
    sta_config = config_dir / "sta_ecc.json"
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [
                    {
                        "corner": "MAX",
                        "temperature": 125,
                        "path": [str(max_lib)],
                        "min_path": [str(early_macro_lib)],
                    },
                    {"corner": "MIN", "temperature": -40, "path": [str(min_lib)]},
                ],
                "signoff": [{"MAX": ["RCworst"], "MIN": ["Cbest"]}],
            }
        ),
        encoding="utf-8",
    )
    rcx_config = config_dir / "rcx_ecc.json"
    rcx_config.write_text(
        json.dumps({"output": str(tmp_path / "rcx_ecc" / "data")}),
        encoding="utf-8",
    )
    incorrect_sta_config = tmp_path / "shared-config" / "sta_ecc.json"
    incorrect_sta_config.parent.mkdir()
    incorrect_sta_config.write_text("{}", encoding="utf-8")
    logger: Any = FakeLogger()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(name="ics55", version="v2", libs=[max_lib, min_lib], sdc=sdc),
        parameters=Parameters(data={"sta_max_paths": 500, "clock": "clk", "frequency_max": 100}),
        config={StepEnum.STA.value: incorrect_sta_config, StepEnum.RCX.value: rcx_config},
        logger=logger,
    )
    step = EccStep(
        name=StepEnum.STA.value,
        directory=sta_step_with_request(tmp_path, {AnalysisData.PARASITICS: "rcx_ecc"}).directory,
        data=EccData(steps={StepEnum.STA.value: tmp_path / "sta_ecc" / "data" / "sta"}),
        report=EccReport(dir=tmp_path / "sta_ecc" / "report"),
        feature=EccFeature(
            dir=tmp_path / "sta_ecc" / "feature",
            db=tmp_path / "sta_ecc" / "feature" / "sta.db.json",
        ),
    )
    module = FakeSynthesisStaModule()

    def export_summary(json_path):
        json_path.write_text(json.dumps({"Instances": {"iopads": {"num": io_cell_count}}}))
        return True

    assert step.feature.db is not None
    step.feature.db.parent.mkdir(parents=True)
    # The classification must come from a fresh export, not this previous run's data.
    step.feature.db.write_text(json.dumps({"Instances": {"iopads": {"num": 1 - io_cell_count}}}))
    monkeypatch.setattr(module, "feature_sammry", export_summary, raising=False)
    if generated_sdc:
        workspace.pdk.sdc = None
        generate_timing_scripts(workspace)
        sdc = workspace.pdk.sdc
    assert sdc is not None
    original_sdc = sdc.read_bytes()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **kwargs: module)
    monkeypatch.setattr(ecc_runner, "save_data", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kwargs: None)

    assert ecc_runner.run_sta(workspace, step) is True

    calls = [payload for name, payload in module.calls if name == "run_timing"]
    assert step.feature.dir is not None
    assert step.report.dir is not None
    assert calls == [
        {
            "config": str(sta_config),
            "work_dir": step.data.steps[StepEnum.STA.value],
            "report_dir": step.report.dir / "MAX_125" / "RCworst",
            "feature_dir": step.feature.dir / "MAX_125" / "RCworst",
            "lib_paths": [str(max_lib)],
            "min_lib_paths": [str(early_macro_lib)],
            "sdc_path": workspace.directory
            / "origin/post_CTS"
            / ("MAX_125_RCworst.tcl" if generated_sdc else "gcd.sdc.ecc.tcl"),
            "spef_path": str(spef_root / "gcd_RCworst_125C.spef"),
            "output_modes": ("report", "structured"),
            "output_sdf": True,
            "max_paths": 500,
            "corner": "MAX_125/RCworst",
        },
        {
            "config": str(sta_config),
            "work_dir": step.data.steps[StepEnum.STA.value],
            "report_dir": step.report.dir / "MIN_m40" / "Cbest",
            "feature_dir": step.feature.dir / "MIN_m40" / "Cbest",
            "lib_paths": [str(min_lib)],
            "min_lib_paths": [],
            "sdc_path": workspace.directory
            / "origin/post_CTS"
            / ("MIN_m40_Cbest.tcl" if generated_sdc else "gcd.sdc.ecc.tcl"),
            "spef_path": str(spef_root / "gcd_Cbest_m40C.spef"),
            "output_modes": ("report", "structured"),
            "output_sdf": True,
            "max_paths": 500,
            "corner": "MIN_m40/Cbest",
        },
    ]
    if generated_sdc:
        assert [
            [
                line
                for line in re.sub(
                    r"[ \t]*\\\n[ \t]*", " ", call["sdc_path"].read_text()
                ).splitlines()
                if line.startswith("set ")
            ]
            for call in calls
        ] == [
            [
                'set top "gcd"',
                'set clk_port_name "clk"',
                'set clk_name "CLK_clk"',
                "set clk_freq_mhz 100.0",
                "set clk_period [expr {1000.0 / $clk_freq_mhz}]",
                f'set corner "{corner}"',
                f'set rc_para "{rc}"',
                *(
                    [
                        'set virtual_clk_name "VCLK_clk"',
                        "set data_inputs [remove_from_collection "
                        "[all_inputs] [get_ports $clk_port_name]]",
                        "set data_outputs [all_outputs]",
                    ]
                    if io_cell_count == 0
                    else []
                ),
            ]
            for corner, rc in (("MAX", "RCworst"), ("MIN", "Cbest"))
        ]
    else:
        assert sdc.read_bytes() == original_sdc


def test_sta_scenario_facts_follow_completed_corners_and_survive_flow_save(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    source = tmp_path / "external.sdc"
    source.touch()
    workspace = Workspace(directory=root, pdk=PDK(sdc=source))
    feature = root / "sta.step.json"
    db = root / "sta.db.json"
    db.write_text(json.dumps({"Instances": {"iopads": {"num": 0}}}))
    step = EccStep(
        name="sta",
        report=EccReport(dir=root / "report"),
        feature=EccFeature(dir=root / "feature", db=db, step=feature),
    )
    local = root / "origin/post_CTS/MAX_125_RCworst.tcl"
    paths = {"MAX": local, "MIN": source}
    items = [
        dict(
            corner=corner, temperature=temp, rcx_corner=rc, liberty_files=[source], spef_file=source
        )
        for corner, temp, rc in [("MAX", 125, "RCworst"), ("MIN", -40, "Cbest")]
    ]
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "collect_sta_signoff_items", lambda *_: items)
    monkeypatch.setattr(ecc_runner, "_workspace_sta_config_path", lambda _: "sta.json")
    monkeypatch.setattr(ecc_runner, "generate_timing_scripts", Mock())
    monkeypatch.setattr(ecc_runner, "step_tcl_path", lambda *args, corner, rc: paths[corner])
    monkeypatch.setattr(ecc_runner, "save_data", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kwargs: None)
    flow = EngineFlow(workspace)
    timing = {"availability": "available"}

    def check_run(expected):
        execute = Mock()
        assert ecc_runner.run_prepared_sta(workspace, step, Mock(), execute)
        assert {c.kwargs["corner"]: c.kwargs["sdc_path"] for c in execute.call_args_list} == {
            corner: root / path for corner, path in expected.items()
        }
        assert json.loads(feature.read_text())["constraints"]["scenarios"] == expected
        assert flow.save_step_flow_facts(step, StateEnum.Success, 1, 2, timing)
        assert json.loads(feature.read_text())["constraints"] == {
            "sdc": timing,
            "scenarios": expected,
        }

    maximum = {"MAX_125/RCworst": "origin/post_CTS/MAX_125_RCworst.tcl"}
    check_run({**maximum, "MIN_m40/Cbest": str(source)})
    items.pop()
    check_run(maximum)


def test_run_sta_does_not_reuse_io_count_after_failed_export(tmp_path, monkeypatch):
    sdc = tmp_path / "gcd.sdc"
    sdc.write_text("# ECC-generated SDC file\n")
    db_feature = tmp_path / "sta.db.json"
    db_feature.write_text(json.dumps({"Instances": {"iopads": {"num": 10}}}))
    workspace = Workspace(directory=tmp_path, pdk=PDK(sdc=sdc))
    step = EccStep(name=StepEnum.STA.value, feature=EccFeature(db=db_feature))
    module = Mock()
    module.feature_sammry.return_value = False
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **kwargs: module)
    monkeypatch.setattr(ecc_runner, "collect_sta_signoff_items", lambda *_: [{}])
    monkeypatch.setattr(ecc_runner, "_workspace_sta_config_path", lambda _: "sta.json")

    with pytest.raises(RuntimeError, match="Cannot export current iDB IO-cell count"):
        ecc_runner.run_sta(workspace, step)

    assert module.run_timing.call_args_list == []


def test_run_sta_returns_false_when_sdc_is_missing(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    max_lib = tmp_path / "pdk" / "max.lib"
    spef = tmp_path / "rcx_ecc" / "output" / "gcd_RCworst_125C.spef"
    for path in (max_lib, spef):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    sta_config = config_dir / "sta_ecc.json"
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [{"corner": "MAX", "temperature": 125, "path": [str(max_lib)]}],
                "signoff": [{"MAX": ["RCworst"]}],
            }
        ),
        encoding="utf-8",
    )
    rcx_config = config_dir / "rcx_ecc.json"
    rcx_config.write_text(
        json.dumps({"output": str(tmp_path / "rcx_ecc" / "data")}),
        encoding="utf-8",
    )
    logger: Any = FakeLogger()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(libs=[max_lib], sdc=None),
        config={StepEnum.STA.value: sta_config, StepEnum.RCX.value: rcx_config},
        logger=logger,
    )
    step = EccStep(
        name=StepEnum.STA.value,
        directory=sta_step_with_request(tmp_path, {AnalysisData.PARASITICS: "rcx_ecc"}).directory,
        data=EccData(steps={StepEnum.STA.value: tmp_path / "sta_ecc" / "data" / "sta"}),
        report=EccReport(dir=tmp_path / "sta_ecc" / "report"),
        feature=EccFeature(dir=tmp_path / "sta_ecc" / "feature"),
    )
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "get_eda_instance", lambda **kwargs: FakeSynthesisStaModule())

    assert ecc_runner.run_sta(workspace, step) is False
    assert logger.errors[0][0] == "STA SDC does not exist: %s"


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
        ("run_filler", filler_config),
        ("repair_antenna",),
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


def test_rcx_checklist_strips_top_module_from_spef_corner(tmp_path):
    checklist = EccRcxChecklist.__new__(EccRcxChecklist)
    checklist.workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="project_gcd_ws_0002", top_module="gcd"),
    )

    assert checklist.spef_corner_name("/rcx/gcd_Cworst_125C.spef") == "Cworst"


def test_rcx_checklist_uses_top_module_for_spef_design_token(tmp_path):
    spef = tmp_path / "gcd_Cworst_125C.spef"
    spef.write_text('*SPEF "IEEE 1481-1998"\n*DESIGN "gcd"\n*NAME_MAP\n')
    checklist = EccRcxChecklist.__new__(EccRcxChecklist)
    checklist.workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="project_gcd_ws_0002", top_module="gcd"),
    )

    assert checklist.check_spef_file(str(spef)) is True


@pytest.mark.parametrize(
    "step_name",
    (
        StepEnum.ROUTING.value,
        StepEnum.LVS.value,
        StepEnum.DRC.value,
        StepEnum.ANTENNA_CHECK.value,
        StepEnum.POWER_ANALYSIS.value,
        StepEnum.EMIR.value,
    ),
)
def test_save_data_writes_geometry_snapshot_for_physical_step(tmp_path, step_name):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(workspace, step_name, None, None)
    module: Any = SnapshotSaveEccModule(write_snapshot=True)

    assert ecc_runner.save_data(workspace, step, module, feature_step=False) is True
    assert module.geometry_output == step.output.geometry
    assert module.geometry_includes_drc is (step_name == StepEnum.DRC.value)
    assert module.geometry_thumbnail == step.output.image
    assert step.output.geometry_manifest is not None
    assert step.output.geometry_manifest.is_file()


def test_save_data_forwards_clock_graph_only_with_capture_enabled(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(
            path=tmp_path / "home" / "params.toml",
            data={"geometry": {"clock_tree": True}},
        ),
    )
    step = build_step(workspace, StepEnum.CTS.value, None, None)
    module: Any = SnapshotSaveEccModule(write_snapshot=True)
    graph = {"timing_source": "cts_fast_sta", "clocks": []}

    assert (
        ecc_runner.save_data(
            workspace,
            step,
            module,
            feature_step=False,
            clock_tree_graph=graph,
        )
        is True
    )
    assert module.clock_tree_stage == "cts"
    assert module.geometry_clock_tree_graph is graph


def test_save_data_preserves_core_utilization_parameter(tmp_path, monkeypatch):
    parameter_path = tmp_path / "home" / "params.toml"
    parameter_path.parent.mkdir()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        parameters=Parameters(
            path=parameter_path,
            data={"core": {"margin": [2, 3], "utilitization": 0.61}},
        ),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    module: Any = SnapshotSaveEccModule(write_snapshot=True)
    monkeypatch.setattr(
        ecc_runner,
        "json_read",
        lambda _path: {
            "Design Layout": {
                "die_bounding_width": 100,
                "die_bounding_height": 50,
                "die_area": 5000,
                "core_bounding_width": 80,
                "core_bounding_height": 30,
                "core_area": 2400,
                "core_usage": 0.42,
            }
        },
    )

    assert ecc_runner.save_data(workspace, step, module, feature_step=False) is True
    assert workspace.parameters.data["core"]["utilitization"] == 0.61
    import tomllib

    with open(parameter_path, "rb") as f:
        assert tomllib.load(f)["params"]["core"]["utilitization"] == 0.61


def test_save_data_fails_when_geometry_snapshot_cannot_be_written(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)

    assert (
        ecc_runner.save_data(
            workspace,
            step,
            _snapshot_module(write_snapshot=False),
            feature_step=False,
        )
        is False
    )


@pytest.mark.parametrize("step_name", (StepEnum.ROUTING.value, StepEnum.LVS.value))
def test_engine_flow_requires_geometry_manifest_for_physical_steps(tmp_path, step_name):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    step = build_step(workspace, step_name, None, None)
    build_step_space(step)
    for output_path in (
        step.output.def_,
        step.output.verilog,
        step.output.gds,
        step.report.step,
        step.feature.step,
    ):
        assert output_path is not None
        output_path.write_text("", encoding="utf-8")
    assert step.output.geometry_manifest is not None
    step.output.geometry_manifest.parent.mkdir(parents=True)
    step.output.geometry_manifest.write_text("schema=ecc.geometry.v1\n", encoding="utf-8")

    assert EngineFlow(workspace).check_step_result(step) is True

    step.output.geometry_manifest.unlink()
    assert EngineFlow(workspace).check_step_result(step) is False
