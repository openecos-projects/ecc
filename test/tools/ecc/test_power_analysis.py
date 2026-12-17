import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

from chipcompiler.data import (
    EccAnalysis,
    EccData,
    EccFeature,
    EccReport,
    EccStep,
    StepEnum,
    Workspace,
)
from chipcompiler.data.pdk import PDK
from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.sta_qor import (
    STA_POWER_REPORT_FILENAME,
    STA_POWER_SUMMARY_FILENAME,
    read_sta_power_summary_json,
)
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from test.tools.ecc.power_fakes import (
    POWER_REPORT_TEXT,
    FakePowerModule,
    FakeSubFlow,
    inline_corner_runner,
    power_workspace,
)

_STA_CONFIGS_DIR = Path(__file__).resolve().parents[3] / "chipcompiler/tools/ecc/configs"


def _default_sta_config():
    return tool_config(_STA_CONFIGS_DIR, "sta_ecc.json", PDK(name="ics55", version="v2"))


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
        (
            "init_pw",
            {
                "output_dir": power_data_dir,
                "lib_paths": [str(liberty)],
                "sdc_path": workspace.directory / "origin/post_CTS/TYP_25_TYPICAL.tcl",
                "spef_path": str(spef),
            },
        ),
        ("run_pw",),
        ("destroy_pw",),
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


def test_power_analysis_uses_typical_signoff_item_even_when_configured_later(tmp_path, monkeypatch):
    power_data_dir = tmp_path / "power_analysis_ecc" / "data" / "pw"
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
    )
    module: Any = FakePowerModule()
    workspace, max_liberty, sdc, max_spef = power_workspace(tmp_path, monkeypatch)
    typical_liberty = tmp_path / "pdk-typ.lib"
    typical_spef = tmp_path / "design-typ.spef"
    for path in (typical_liberty, typical_spef):
        path.write_text("input\n", encoding="utf-8")
    sdc.write_text("# ECC-generated SDC file\n", encoding="utf-8")
    config_path = tmp_path / "config/sta_ecc.json"
    config_path.parent.mkdir()
    # MAX is listed first so the nominal pass must still pick TYP/TYPICAL.
    config = _default_sta_config()
    config["signoff"] = [{"MAX": ["Cworst"], "TYP": ["TYPICAL"]}]
    config_path.write_text(json.dumps(config))
    workspace.config["sta"] = config_path
    generate_timing_scripts(workspace)
    monkeypatch.setattr(
        ecc_runner,
        "collect_sta_signoff_items",
        lambda _workspace, _step: [
            {
                "corner": "MAX",
                "temperature": 125,
                "rcx_corner": "Cworst",
                "liberty_files": [str(max_liberty)],
                "spef_file": str(max_spef),
            },
            {
                "corner": "TYP",
                "temperature": 25,
                "rcx_corner": "TYPICAL",
                "liberty_files": [str(typical_liberty)],
                "spef_file": str(typical_spef),
            },
        ],
    )
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(
        ecc_runner,
        "save_data",
        lambda **_kwargs: module.calls.append(("save_data",)) or True,
    )
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **_: None)
    monkeypatch.setattr(ecc_runner, "run_power_corner_processes", inline_corner_runner(module))

    assert ecc_runner.run_power_analysis(workspace, step, module) is True

    init_pw = next(arguments for name, arguments in module.calls if name == "init_pw")
    assert init_pw["lib_paths"] == [str(typical_liberty)]
    assert init_pw["spef_path"] == str(typical_spef)
    assert init_pw["sdc_path"] == (
        workspace.directory / "origin" / "post_CTS" / "TYP_25_TYPICAL.tcl"
    )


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
        (
            "init_pw",
            {
                "output_dir": power_data_dir,
                "lib_paths": [str(liberty)],
                "sdc_path": workspace.directory / "origin/post_CTS/TYP_25_TYPICAL.tcl",
                "spef_path": str(spef),
            },
        ),
        ("run_pw",),
        ("destroy_pw",),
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


def test_power_analysis_native_module_methods_forward_to_ecc(tmp_path):
    native = Mock()
    native.spef_init.return_value = True
    native.init_pw.return_value = True
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = native

    assert (
        module.init_pw(
            tmp_path,
            lib_paths=[Path("/pdk/lib.lib")],
            sdc_path=Path("/ws/design.sdc"),
            spef_path=Path("/ws/design.spef"),
        )
        is True
    )
    assert module.run_pw() is native.run_pw.return_value
    assert module.destroy_pw() is native.destroy_pw.return_value
    assert native.mock_calls[:4] == [
        call.lib_init(lib_paths=[Path("/pdk/lib.lib")]),
        call.sdc_init(Path("/ws/design.sdc")),
        call.spef_init(Path("/ws/design.spef")),
        call.init_pw(config_dict={"-temp_directory_path": str(tmp_path)}),
    ]
    native.run_pw.assert_called_once_with("average", window_ns=None)
    native.destroy_pw.assert_called_once_with()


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


def test_power_replay_native_config_is_opt_in_and_uses_string_path(tmp_path):
    native = Mock()
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = native
    geometry = tmp_path / "geometry/power"
    module.init_pw(tmp_path, replay_geometry_dir=geometry)
    native.init_pw.assert_called_once_with(
        config_dict={
            "-temp_directory_path": str(tmp_path),
            "-replay_geometry_directory": str(geometry),
        }
    )


def test_power_rerun_invalidates_geometry_without_touching_live_replay(tmp_path):
    from chipcompiler.tools.ecc.power_artifacts import discard_power_artifacts

    geometry = tmp_path / "geometry"
    for name in ("power", "power.tmp", "replay"):
        (geometry / name).mkdir(parents=True)
        (geometry / name / "data").write_text("previous")
    discard_power_artifacts(tmp_path / "data", tmp_path / "feature", geometry_dir=geometry)
    assert sorted(p.name for p in geometry.iterdir()) == ["replay"]
