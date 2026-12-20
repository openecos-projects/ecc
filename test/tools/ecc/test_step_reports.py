import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import EccStep, OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.utility.json import JsonReadError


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


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            {"LayerSettings": {"routing_layer_1st": "MET2"}, "INPUT": {"thread_number": 7}},
            ("MET2", 7),
        ),
        ({"LayerSettings": {"routing_layer_1st": ""}, "INPUT": {}}, ("", 4)),
        ({"INPUT": {"thread_number": 0}}, ("", 0)),
        ({"INPUT": {"thread_number": -(2**31)}}, ("", -(2**31))),
        ({"LayerSettings": {}, "INPUT": {"thread_number": 2**31 - 1}}, ("", 2**31 - 1)),
        ({}, ("", 4)),
    ],
)
def test_cts_forwards_db_settings_to_native(tmp_path, monkeypatch, data, expected):
    monkeypatch.setenv("ECC_THREADS", "3")
    native = Mock()
    module = EccDbModule(native)
    db_config = tmp_path / "db.json"
    db_config.write_text(json.dumps(data))
    timing = tmp_path / "timing.json"
    native.run_cts.side_effect = lambda *_: timing.write_text("{}")
    module.update_sta_data_config(db_config, tmp_path, [tmp_path / "clk.lib"], "clk.sdc")
    assert module.run_cts("cts.json", tmp_path, timing_json=timing)
    anchor, threads = expected
    native.run_cts.assert_called_once_with(
        "cts.json",
        {
            "liberty_files": [str(tmp_path / "clk.lib")],
            "sdc_file": "clk.sdc",
            "work_dir": str(tmp_path),
            "timing_json": str(timing),
            "routing_layer_1st": anchor,
            "thread_number": threads,
        },
    )


@pytest.mark.parametrize("no_config", [None, ""])
def test_cts_reconfiguration_drops_previous_platform_settings(tmp_path, no_config):
    module = EccDbModule(Mock())
    db_config = tmp_path / "db.json"
    db_config.write_text(json.dumps({"INPUT": {"thread_number": 7}}))
    module.update_sta_data_config(str(db_config), tmp_path, ["a.lib"], "a.sdc")
    module.cts_timing = {"clock_count": 5}
    module.update_sta_data_config(no_config, tmp_path, ["b.lib"], "b.sdc")
    assert module.feature_cts_timing() == {}
    assert module.cts_inputs == {"liberty_files": ["b.lib"], "sdc_file": "b.sdc"}


@pytest.mark.parametrize(
    ("data", "field"),
    [
        ([], "object"),
        ({"INPUT": None}, "INPUT"),
        ({"LayerSettings": []}, "LayerSettings"),
        ({"LayerSettings": {"routing_layer_1st": 4}}, "routing_layer_1st"),
        ({"LayerSettings": {"routing_layer_1st": None}}, "routing_layer_1st"),
        *[
            ({"INPUT": {"thread_number": invalid}}, "thread_number")
            for invalid in (True, None, 2.5, "4", -(2**31) - 1, 2**31)
        ],
    ],
)
def test_cts_rejects_invalid_db_settings_without_reusing_inputs(tmp_path, data, field):
    module = EccDbModule(Mock())
    module.update_sta_data_config(None, tmp_path, ["stale.lib"], "stale.sdc")
    module.cts_timing = {"clock_count": 5}
    db_config = tmp_path / "db.json"
    db_config.write_text(json.dumps(data))
    with pytest.raises(ValueError, match=field):
        module.update_sta_data_config(db_config, tmp_path, ["new.lib"], "new.sdc")
    assert module.cts_inputs == {}
    assert module.feature_cts_timing() == {}


def test_cts_rereads_changed_settings_from_same_path(tmp_path):
    module = EccDbModule(Mock())
    config = tmp_path / "db.json"
    config.write_text(json.dumps({"INPUT": {"thread_number": 9}}))
    module.update_sta_data_config(config, tmp_path, ["a.lib"], "a.sdc")
    config.write_text(json.dumps({"LayerSettings": {"routing_layer_1st": "met1"}}))
    module.update_sta_data_config(config, tmp_path, ["b.lib"], "b.sdc")
    assert module.cts_inputs == {
        "liberty_files": ["b.lib"],
        "sdc_file": "b.sdc",
        "routing_layer_1st": "met1",
        "thread_number": 4,
    }


@pytest.mark.parametrize(("path", "error"), [(Path(""), FileNotFoundError), (False, TypeError)])
def test_cts_invalid_path_is_not_a_standalone_call(tmp_path, path, error):
    module = EccDbModule(Mock())
    module.update_sta_data_config(None, tmp_path, ["old.lib"], "old.sdc")
    with pytest.raises(error):
        module.update_sta_data_config(path, tmp_path, [], "new.sdc")
    assert module.cts_inputs == {}


def test_cts_reconfiguring_from_missing_or_corrupt_file_clears_inputs(tmp_path):
    module = EccDbModule(Mock())
    db_config = tmp_path / "db.json"
    for error in (FileNotFoundError, JsonReadError):
        module.update_sta_data_config(None, tmp_path, ["a.lib"], "a.sdc")
        with pytest.raises(error):
            module.update_sta_data_config(db_config, tmp_path, [], "b.sdc")
        assert module.cts_inputs == {}
        db_config.write_text("{")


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


def test_feature_eval_map_uses_native_egr_and_isolates_scratch(tmp_path):
    native = Mock()
    path = tmp_path / "feature" / "placement.map.json"
    payload = {
        "Wirelength": {"HPWL": 1200, "GRWL": 1730},
        "Congestion": {"overflow": {"max": {"union": 4}, "total": {"union": 10}}},
    }

    def evaluate(*, json_path, work_dir, threads):
        assert json_path == path
        assert work_dir.is_dir() and work_dir != Path.cwd()
        assert threads == 1
        (work_dir / "egr.log").touch()
        json_path.write_text(json.dumps(payload))
        return payload

    native.eval_map.side_effect = evaluate
    assert EccDbModule(native).feature_eval_map(path)
    assert json.loads(path.read_text()) == payload
    assert not native.eval_map.call_args.kwargs["work_dir"].exists()


def test_filler_feature_replaces_previous_report(tmp_path):
    native = Mock()
    native.placement_eval.return_value = {"placed_instances": 5}
    path = tmp_path / "filler.step.json"
    path.write_text('{"filler": {"placed_instances": 1}}')

    EccDbModule(native).feature_step("filler", path)

    assert json.loads(path.read_text()) == {"filler": {"placed_instances": 5}}
