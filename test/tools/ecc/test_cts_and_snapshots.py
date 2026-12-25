"""CTS execution and the geometry snapshots saved by the ECC runner."""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

import pytest

from chipcompiler.data import (
    OriginDesign,
    Parameters,
    StateEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.metrics import build_metrics_cts
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from test.tools.ecc.fakes import _fake_logger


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
    workspace.parameters.data["geometry"] = {"clock_tree": capture}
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
        workspace=workspace, step=step, ecc_module=module, clock_tree_graph={"clocks": []}
    )
    save_timing.assert_not_called()
    analysis.assert_called_once()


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
