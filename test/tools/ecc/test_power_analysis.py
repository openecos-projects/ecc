import json
from typing import Any
from unittest.mock import Mock

from chipcompiler.analysis.qor.power import read_sta_power_summary_json
from chipcompiler.analysis.qor.sta import configured_sta_artifact_directories
from chipcompiler.data.artifacts.names import STA_POWER_REPORT_FILENAME, STA_POWER_SUMMARY_FILENAME
from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccAnalysis, EccData, EccFeature, EccReport, EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc.power.publication import discard_power_artifacts
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from test.tools.ecc.power_fakes import (
    POWER_REPORT_TEXT,
    FakePowerModule,
    FakeSubFlow,
    power_workspace,
    stub_power_pool,
)
from test.tools.ecc.sta_requests import signoff_step


def _pw_paths(output):
    return ("update_step_paths", {"output_dir": output / "work", "feature_dir": output / "feature"})


def test_power_analysis_uses_its_own_data_directory_and_native_lifecycle(tmp_path, monkeypatch):
    power_data_dir = tmp_path / "power_analysis_ecc" / "data" / "pw"
    analysis_dir = tmp_path / "power_analysis_ecc" / "analysis"
    analysis_dir.mkdir(parents=True)
    step: Any = EccStep(
        name=StepEnum.POWER_ANALYSIS.value,
        directory=tmp_path / "power_analysis_ecc",
        data=EccData(
            dir=tmp_path / "power_analysis_ecc" / "data",
            steps={StepEnum.POWER_ANALYSIS.value: power_data_dir},
        ),
        feature=EccFeature(dir=tmp_path / "power_analysis_ecc" / "feature"),
        report=EccReport(
            dir=tmp_path / "power_analysis_ecc" / "report",
            step=tmp_path / "power_analysis_ecc" / "report" / "power_analysis.rpt",
        ),
        analysis=EccAnalysis(qor_metrics=analysis_dir / "qor_metrics.json"),
    )
    module: Any = FakePowerModule()
    workspace, liberty, sdc, spef = power_workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(
        ecc_runner,
        "save_data",
        lambda **_kwargs: module.calls.append(("save_data",)) or True,
    )
    monkeypatch.setattr(
        ecc_runner,
        "run_analysis",
        lambda **_kwargs: module.calls.append(("run_analysis",)),
    )

    assert ecc_runner.run_power_analysis(workspace, step, module) is True
    assert module.calls == [
        (
            "update_step_paths",
            {"output_dir": step.data.dir, "feature_dir": step.feature.dir},
        ),
        ("feature_sammry", step.data.dir / "timing_context.json"),
        _pw_paths(power_data_dir),
        (
            "init_pw",
            {
                "output_dir": power_data_dir,
                "lib_paths": [str(liberty)],
                "sdc_path": workspace.directory / "origin/post_CTS/TYP_25_TYPICAL.tcl",
                "spef_path": str(spef),
                "replay_geometry_dir": "",
                "reuse_liberty": True,
            },
        ),
        ("run_pw",),
        ("destroy_pw",),
        ("update_step_paths", {"output_dir": step.data.dir, "feature_dir": step.feature.dir}),
        ("save_data",),
        ("run_analysis",),
    ]
    assert not (power_data_dir / "power_reporter" / STA_POWER_REPORT_FILENAME).exists()
    assert step.report.step.read_text(encoding="utf-8") == POWER_REPORT_TEXT
    assert read_sta_power_summary_json(step.feature.dir / STA_POWER_SUMMARY_FILENAME) is not None
    power_step = json.loads(
        (step.feature.dir / "power_analysis.step.json").read_text(encoding="utf-8")
    )
    assert power_step["power_summary"]["internal_uw"] == 1000.0
    assert "metrics" not in power_step
    power_metrics = json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))
    assert {record["id"] for record in power_metrics["metrics"]} == {
        "power_analysis_internal_uw",
        "power_analysis_switching_uw",
        "power_analysis_dynamic_uw",
        "power_analysis_leakage_uw",
        "power_analysis_computed_total_uw",
    }
    assert {record["source"]["path"] for record in power_metrics["metrics"]} == {
        "feature/power_analysis.step.json"
    }


def test_power_analysis_uses_typical_signoff_item_even_when_configured_later(
    timing_workspace, monkeypatch
):
    workspace = timing_workspace
    step = signoff_step(workspace, StepEnum.POWER_ANALYSIS)
    assert step.directory is not None
    step.input.def_ = step.directory / "design.def"
    step.input.def_.touch()
    module: Any = FakePowerModule()
    worker = FakePowerModule()
    stub_power_pool(monkeypatch, worker)
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "save_data", lambda **_: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **_: None)

    assert ecc_runner.run_power_analysis(workspace, step, module) is True

    assert not any(entry[0] == "init_pw" for entry in module.calls)
    calls = [entry[1] for entry in worker.calls if entry[0] == "init_pw"]
    assert len(calls) == 13
    config = json.loads(workspace.config["sta"].read_text())
    typical = next(item for item in config["liberty"] if item["corner"] == "TYP")
    nominal = [args for args in calls if args["output_dir"] == step.directory / "data/pw"]
    assert nominal == [
        {
            "output_dir": step.directory / "data/pw",
            "lib_paths": typical["path"],
            "replay_geometry_dir": "",
            "reuse_liberty": True,
            "spef_path": str(workspace.directory / "rcx_ecc/output/gcd_TYPICAL_25C.spef"),
            "sdc_path": workspace.directory / "origin/post_CTS/TYP_25_TYPICAL.tcl",
        }
    ]
    report = step.directory / "report"
    feature = step.directory / "feature"
    assert (report / "power_analysis.rpt").read_text() == POWER_REPORT_TEXT
    summary = json.loads((feature / "power_analysis.step.json").read_text())
    assert (summary["corner"], summary["rc"], summary["temp"]) == ("TYP", "TYPICAL", 25)
    for name, directory in configured_sta_artifact_directories(workspace, report):
        assert (directory / STA_POWER_REPORT_FILENAME).is_file()
        assert (feature / name / STA_POWER_SUMMARY_FILENAME).is_file()


def test_power_analysis_requires_native_power_report(tmp_path, monkeypatch):
    power_data_dir = tmp_path / "power_analysis_ecc" / "data" / "pw"
    step: Any = EccStep(
        name=StepEnum.POWER_ANALYSIS.value,
        data=EccData(
            dir=tmp_path / "power_analysis_ecc" / "data",
            steps={StepEnum.POWER_ANALYSIS.value: power_data_dir},
        ),
        feature=EccFeature(dir=tmp_path / "power_analysis_ecc" / "feature"),
        report=EccReport(
            dir=tmp_path / "power_analysis_ecc" / "report",
            step=tmp_path / "power_analysis_ecc" / "report" / "power_analysis.rpt",
        ),
    )
    module: Any = FakePowerModule()
    workspace, liberty, sdc, spef = power_workspace(tmp_path, monkeypatch)
    module.emit_report = False
    stale_report = power_data_dir / "power_reporter" / STA_POWER_REPORT_FILENAME
    stale_report.parent.mkdir(parents=True)
    stale_report.write_text("stale power\n")
    stale_summary = step.feature.dir / STA_POWER_SUMMARY_FILENAME
    stale_summary.parent.mkdir(parents=True)
    stale_summary.write_text("{}\n")
    stale_published_report = step.report.step
    stale_published_report.parent.mkdir(parents=True)
    stale_published_report.write_text("stale published power\n")
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)

    assert ecc_runner.run_power_analysis(workspace, step, module) is False
    assert not stale_report.exists()
    assert not stale_summary.exists()
    assert not stale_published_report.exists()
    assert module.calls == [
        (
            "update_step_paths",
            {"output_dir": step.data.dir, "feature_dir": step.feature.dir},
        ),
        ("feature_sammry", step.data.dir / "timing_context.json"),
        _pw_paths(power_data_dir),
        (
            "init_pw",
            {
                "output_dir": power_data_dir,
                "lib_paths": [str(liberty)],
                "sdc_path": workspace.directory / "origin/post_CTS/TYP_25_TYPICAL.tcl",
                "spef_path": str(spef),
                "replay_geometry_dir": "",
                "reuse_liberty": True,
            },
        ),
        ("run_pw",),
        ("destroy_pw",),
        ("update_step_paths", {"output_dir": step.data.dir, "feature_dir": step.feature.dir}),
    ]


def test_power_analysis_requires_configured_spef(tmp_path, monkeypatch):
    power_data_dir = tmp_path / "power_analysis_ecc" / "data" / "pw"
    step: Any = EccStep(
        name=StepEnum.POWER_ANALYSIS.value,
        data=EccData(
            dir=tmp_path / "power_analysis_ecc" / "data",
            steps={StepEnum.POWER_ANALYSIS.value: power_data_dir},
        ),
        feature=EccFeature(dir=tmp_path / "power_analysis_ecc" / "feature"),
    )
    module: Any = FakePowerModule()
    workspace, _liberty, _sdc, spef = power_workspace(tmp_path, monkeypatch)
    spef.unlink()
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)

    assert ecc_runner.run_power_analysis(workspace, step, module) is False
    assert module.calls == [
        (
            "update_step_paths",
            {"output_dir": step.data.dir, "feature_dir": step.feature.dir},
        ),
        ("feature_sammry", step.data.dir / "timing_context.json"),
    ]


def test_power_analysis_forwards_dataset_and_window_without_leaking_options(tmp_path):
    native = Mock()
    module = EccDbModule(native)
    native.run_pw.return_value = tmp_path / "power_2.tsv"
    assert module.init_pw(tmp_path, vcd_path=tmp_path / "activity.vcd")
    assert module.run_pw("windowed", window_ns=10.0) == tmp_path / "power_2.tsv"
    options = native.run_pw.call_args.kwargs["options"]
    assert options["mode"] == "windowed" and options["window_ns"] == 10.0
    assert options["vcd_file"] == str(tmp_path / "activity.vcd")
    assert module.destroy_pw()
    assert module.init_pw(tmp_path)
    assert module.run_pw() == tmp_path / "power_2.tsv"
    options = native.run_pw.call_args.kwargs["options"]
    assert options["mode"] == "average" and "window_ns" not in options and "vcd_file" not in options


def test_run_step_dispatches_power_analysis(monkeypatch, tmp_path):
    workspace = Workspace(directory=tmp_path)
    step: Any = EccStep(name=StepEnum.POWER_ANALYSIS.value)
    run_power_analysis = Mock(return_value=True)
    monkeypatch.setattr(ecc_runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(ecc_runner, "run_power_analysis", run_power_analysis)

    assert ecc_runner.run_step(workspace, step) is True
    run_power_analysis.assert_called_once_with(workspace=workspace, step=step, ecc_module=None)


def test_power_analysis_subflow_and_directory_contract(tmp_path):
    step: Any = EccStep(
        name=StepEnum.POWER_ANALYSIS.value,
        subflow=Mock(path=tmp_path / "subflow.json", steps=[]),
    )
    EccSubFlow(Workspace(directory=tmp_path), step)

    assert STEP_DIRECTORIES[StepEnum.POWER_ANALYSIS.value] == "power_analysis_ecc"
    assert [item["name"] for item in step.subflow.steps] == [
        EccSubFlowEnum.load_data.value,
        EccSubFlowEnum.run_power_analysis.value,
        EccSubFlowEnum.save_data.value,
        EccSubFlowEnum.analysis.value,
    ]


def test_power_replay_native_config_is_opt_in_and_uses_string_path(tmp_path, monkeypatch):
    monkeypatch.setenv("ECC_THREADS", "6")
    native = Mock()
    module = EccDbModule(native)
    geometry = tmp_path / "geometry/power"
    defaults = {
        "temp_directory_path": str(tmp_path),
        "liberty_files": [],
        "sdc_file": "",
        "spef_file": "",
        "thread_number": 6,
        "mode": "average",
    }
    module.init_pw(tmp_path)
    module.run_pw()
    native.run_pw.assert_called_once_with(options=defaults)

    module.init_pw(tmp_path, replay_geometry_dir=geometry)
    module.run_pw()
    native.run_pw.assert_called_with(
        options={**defaults, "replay_geometry_directory": str(geometry)}
    )


def test_power_rerun_invalidates_geometry_without_touching_live_replay(tmp_path):
    geometry = tmp_path / "geometry"
    for name in ("power", "power.tmp", "replay"):
        (geometry / name).mkdir(parents=True)
        (geometry / name / "data").write_text("previous")
    discard_power_artifacts(tmp_path / "data", tmp_path / "feature", geometry_dir=geometry)
    assert sorted(p.name for p in geometry.iterdir()) == ["replay"]
