import json
from pathlib import Path
from unittest.mock import Mock

from chipcompiler.data import EccStep, OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.eccdb_module import EccDbModule


def test_cts_module_preserves_native_qor_and_reads_fast_sta(tmp_path):
    native = Mock()
    module = EccDbModule(native)
    module.update_sta_data_config(None, tmp_path, [tmp_path / "clock.lib"], tmp_path / "clock.sdc")
    summary = {"cts": {"buffer_num": 4, "buffer_area": 12.5}}
    timing = {"availability": "available", "clock_count": 1}

    def native_cts(config, options):
        assert config == tmp_path / "cts.json"
        assert options["work_dir"] == str(tmp_path)
        Path(options["step_json"]).write_text(json.dumps(summary))
        Path(options["timing_json"]).write_text(json.dumps(timing))

    native.run_cts.side_effect = native_cts
    step_json = tmp_path / "cts.step.json"

    assert module.run_cts(tmp_path / "cts.json", tmp_path, step_json=step_json)
    module.feature_step("cts", step_json)
    assert json.loads(step_json.read_text()) == summary
    assert module.feature_cts_timing() == timing
    native.placement_eval.assert_not_called()


def test_routing_runner_preserves_native_summary(tmp_path, monkeypatch):
    native = Mock()
    module = EccDbModule(native)
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="top", top_module="top"),
        config={StepEnum.ROUTING.value: tmp_path / "rt.json"},
    )
    step = build_step(workspace, StepEnum.ROUTING.value, None, None)
    build_step_space(step)
    summary = {"routing": {"LA": {"total_demand": 17}, "DR": [{"iter": 1, "total_via_num": 8}]}}

    def native_route(config, options):
        assert config == tmp_path / "rt.json"
        Path(options["step_json"]).write_text(json.dumps(summary))

    def save(*, step: EccStep, ecc_module, **_kwargs):
        ecc_module.feature_step(step.name, step.feature.step)
        return True

    native.run_rt.side_effect = native_route
    monkeypatch.setattr(runner, "EccSubFlow", Mock())
    monkeypatch.setattr(runner, "get_eda_instance", lambda **_: module)
    monkeypatch.setattr(runner, "save_data", save)
    monkeypatch.setattr(runner, "run_analysis", Mock())

    assert runner.run_routing(workspace, step, module)
    assert step.feature.step is not None
    assert json.loads(step.feature.step.read_text()) == summary
    native.placement_eval.assert_not_called()


def test_routing_module_allows_omitting_feature_path():
    native = Mock()
    assert EccDbModule(native).run_routing("rt.json")
    native.run_rt.assert_called_once_with("rt.json")
