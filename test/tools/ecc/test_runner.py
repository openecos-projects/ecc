import json
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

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
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum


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


class FakeCtsModule:
    def __init__(self, timing_quality, *, run_ok=True):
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


class SnapshotSaveEccModule:
    def __init__(self, *, write_snapshot: bool):
        self.write_snapshot = write_snapshot

    def def_save(self, **_kwargs):
        return True

    def verilog_save(self, **_kwargs):
        return True

    def save_data(self, path, *, codec):
        if not self.write_snapshot:
            return False
        path.write_bytes(b"EDB")
        return True

    def render_thumbnail_png(self, path):
        path.write_bytes(b"PNG")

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
    assert module.calls[2][1]["step_json"] == step.feature.step
    assert feature["cts"] == {
        "buffer_num": 3,
        "timing_quality": timing_quality,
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
                "lib_gds_paths": [],
            },
        ),
        ("save_data",),
    ]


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
    assert step.output.db is not None and Path(step.output.db).is_file()
    assert step.output.image is not None and step.output.image.is_file()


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


def test_save_data_fails_when_geometry_snapshot_cannot_be_written(tmp_path, monkeypatch):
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
