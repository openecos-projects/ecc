import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE
from chipcompiler.data import (
    EccAnalysis,
    EccData,
    EccFeature,
    EccReport,
    EccStep,
    OriginDesign,
    StepEnum,
    Workspace,
)
from chipcompiler.data.pdk import PDK
from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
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

POWER_REPORT_TEXT = """\
Cell Internal Power  =    1.0000 mW
Net Switching Power  =    2.0000 mW
Total Dynamic Power  =    3.0000 mW
Cell Leakage Power   =    4.0000 uW
"""

_STA_CONFIGS_DIR = Path(__file__).resolve().parents[3] / "chipcompiler/tools/ecc/configs"


def _default_sta_config():
    return tool_config(_STA_CONFIGS_DIR, "sta_ecc.json", PDK(name="ics55", version="v2"))


def _multicorner_sta_config():
    config = _default_sta_config()
    config["signoff"] = [
        {
            "MAX": ["Cworst", "RCworst"],
            "WCL": ["Cworst", "RCworst"],
            "TYP": ["TYPICAL"],
            "MIN": ["Cbest", "RCbest"],
            "ML": ["Cbest", "RCbest"],
        }
    ]
    return config


class FakePowerModule:
    def __init__(self):
        self.calls = []
        self.output_dir = None
        self.emit_report = True

    def update_step_paths(self, output_dir, feature_dir):
        self.calls.append(
            ("update_step_paths", {"output_dir": output_dir, "feature_dir": feature_dir})
        )

    def feature_sammry(self, json_path):
        self.calls.append(("feature_sammry", json_path))
        json_path.write_text(json.dumps({"Instances": {"iopads": {"num": 0}}}))
        return True

    def init_pw(self, output_dir, lib_paths, sdc_path, spef_path, replay_geometry_dir=""):
        self.calls.append(
            (
                "init_pw",
                {
                    "output_dir": output_dir,
                    "lib_paths": lib_paths,
                    "sdc_path": sdc_path,
                    "spef_path": spef_path,
                },
            )
        )
        self.output_dir = Path(output_dir)
        return True

    def run_pw(self):
        self.calls.append(("run_pw",))
        if self.emit_report:
            assert self.output_dir is not None
            power_report_dir = self.output_dir / "power_reporter"
            power_report_dir.mkdir(parents=True)
            (power_report_dir / STA_POWER_REPORT_FILENAME).write_text(POWER_REPORT_TEXT)
            (power_report_dir / "instance_power.tsv").write_text(
                "instance_name\ttotal_power_w\na\t1.0\n"
            )
        return True

    def destroy_pw(self):
        self.calls.append(("destroy_pw",))
        return True


class FakeSubFlow:
    def __init__(self, **_kwargs):
        self.updates = []

    def update_step(self, **kwargs):
        self.updates.append(kwargs)


def _power_workspace(tmp_path, monkeypatch):
    liberty = tmp_path / "pdk.lib"
    sdc = tmp_path / "design.sdc"
    spef = tmp_path / "design.spef"
    for path in (liberty, sdc, spef):
        path.write_text("input\n", encoding="utf-8")
    sdc.write_text(SDC_INPUT_TEMPLATE)
    monkeypatch.setattr(
        ecc_runner,
        "collect_sta_signoff_items",
        lambda _workspace, _step: [
            {
                "corner": "TYP",
                "rcx_corner": "TYPICAL",
                "liberty_files": [str(liberty)],
                "spef_file": str(spef),
            }
        ],
    )
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(name="ics55", version="v2"),
    )
    workspace.parameters.data.update(SdcInputs.from_file(sdc).parameters())
    generate_timing_scripts(workspace)
    return workspace, liberty, sdc, spef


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
    workspace, liberty, sdc, spef = _power_workspace(tmp_path, monkeypatch)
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
    workspace, max_liberty, sdc, max_spef = _power_workspace(tmp_path, monkeypatch)
    typical_liberty = tmp_path / "pdk-typ.lib"
    typical_spef = tmp_path / "design-typ.spef"
    for path in (typical_liberty, typical_spef):
        path.write_text("input\n", encoding="utf-8")
    sdc.write_text("# ECC-generated SDC file\n", encoding="utf-8")
    config_path = tmp_path / "config/sta_ecc.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps(_multicorner_sta_config()))
    workspace.config["sta"] = config_path
    generate_timing_scripts(workspace)
    monkeypatch.setattr(
        ecc_runner,
        "collect_sta_signoff_items",
        lambda _workspace, _step: [
            {
                "corner": "MAX",
                "rcx_corner": "Cworst",
                "liberty_files": [str(max_liberty)],
                "spef_file": str(max_spef),
            },
            {
                "corner": "TYP",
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
    workspace, liberty, sdc, spef = _power_workspace(tmp_path, monkeypatch)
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
    workspace, _liberty, _sdc, spef = _power_workspace(tmp_path, monkeypatch)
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
    native.run_pw.assert_called_once_with()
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


def _format_power_report(internal_mw: float, switching_mw: float, leakage_uw: float) -> str:
    dynamic_mw = internal_mw + switching_mw
    return (
        f"Cell Internal Power  =    {internal_mw:.4f} mW\n"
        f"Net Switching Power  =    {switching_mw:.4f} mW\n"
        f"Total Dynamic Power  =    {dynamic_mw:.4f} mW\n"
        f"Cell Leakage Power   =    {leakage_uw:.4f} uW\n"
    )


def test_power_analysis_runs_multicorner_signoff_deduplicating_nominal(tmp_path, monkeypatch):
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

    corner_specs = [
        ("MAX", 125, "Cworst", _format_power_report(0.8, 1.4, 250.0)),
        ("WCL", -40, "RCworst", _format_power_report(0.7, 1.3, 15.0)),
        ("TYP", 25, "TYPICAL", _format_power_report(1.0, 2.0, 40.0)),
        ("MIN", -40, "Cbest", _format_power_report(1.3, 2.2, 30.0)),
        ("ML", 125, "RCbest", _format_power_report(1.5, 2.6, 900.0)),
    ]
    report_by_spef: dict[str, str] = {}
    signoff_items: list[dict] = []
    for corner, temp, rc, report_text in corner_specs:
        lib_path = tmp_path / f"{corner}_{rc}.lib"
        spef_path = tmp_path / f"gcd_{rc}_{temp}C.spef"
        lib_path.write_text("lib\n", encoding="utf-8")
        spef_path.write_text("*SPEF\n", encoding="utf-8")
        report_by_spef[str(spef_path)] = report_text
        signoff_items.append(
            {
                "corner": corner,
                "temperature": temp,
                "rcx_corner": rc,
                "liberty_files": [str(lib_path)],
                "spef_file": str(spef_path),
            }
        )

    class MultiCornerFakePowerModule(FakePowerModule):
        def __init__(self):
            super().__init__()
            self.current_spef = ""

        def init_pw(self, output_dir, lib_paths, sdc_path, spef_path, replay_geometry_dir=""):
            self.current_spef = str(spef_path)
            return super().init_pw(output_dir, lib_paths, sdc_path, spef_path, replay_geometry_dir)

        def run_pw(self):
            self.calls.append(("run_pw",))
            assert self.output_dir is not None
            power_report_dir = self.output_dir / "power_reporter"
            power_report_dir.mkdir(parents=True, exist_ok=True)
            (power_report_dir / STA_POWER_REPORT_FILENAME).write_text(
                report_by_spef[self.current_spef],
                encoding="utf-8",
            )
            (power_report_dir / "instance_power.tsv").write_text("inst\t1.0\n", encoding="utf-8")
            return True

    workspace, _lib, sdc, _spef = _power_workspace(tmp_path, monkeypatch)
    config_path = tmp_path / "config" / "sta_ecc.json"
    config_path.parent.mkdir(exist_ok=True)
    config_path.write_text(json.dumps(_multicorner_sta_config()), encoding="utf-8")
    workspace.config["sta"] = config_path
    generate_timing_scripts(workspace)
    monkeypatch.setattr(ecc_runner, "collect_sta_signoff_items", lambda _w, _s: signoff_items)
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "save_data", lambda **_kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **_kwargs: None)

    module: Any = MultiCornerFakePowerModule()
    assert ecc_runner.run_power_analysis(workspace, step, module) is True

    init_calls = [entry[1] for entry in module.calls if entry[0] == "init_pw"]
    assert len(init_calls) == 5
    # Nominal TYP/TYPICAL runs first into data/pw and is not re-run.
    assert init_calls[0]["output_dir"] == power_data_dir
    assert init_calls[0]["sdc_path"] == workspace.directory / "origin/post_CTS/TYP_25_TYPICAL.tcl"
    assert (power_data_dir / "power_reporter" / "instance_power.tsv").is_file()

    # Non-nominal corners run into data/pw_corners/<corner>_<temp>/<rc> with per-corner SDCs.
    assert [call_args["output_dir"] for call_args in init_calls[1:]] == [
        step.data.dir / "pw_corners" / "MAX_125" / "Cworst",
        step.data.dir / "pw_corners" / "WCL_m40" / "RCworst",
        step.data.dir / "pw_corners" / "MIN_m40" / "Cbest",
        step.data.dir / "pw_corners" / "ML_125" / "RCbest",
    ]
    assert [call_args["sdc_path"] for call_args in init_calls[1:]] == [
        workspace.directory / "origin/post_CTS/MAX_125_Cworst.tcl",
        workspace.directory / "origin/post_CTS/WCL_m40_RCworst.tcl",
        workspace.directory / "origin/post_CTS/MIN_m40_Cbest.tcl",
        workspace.directory / "origin/post_CTS/ML_125_RCbest.tcl",
    ]

    # Nominal top-level report and summary stay at TYP/TYPICAL.
    assert step.report.step.read_text(encoding="utf-8") == corner_specs[2][3]
    nominal_summary = read_sta_power_summary_json(step.feature.dir / STA_POWER_SUMMARY_FILENAME)
    assert nominal_summary is not None
    assert nominal_summary.internal_uw == 1000.0
    assert nominal_summary.leakage_uw == 40.0

    # Per-corner reports and summaries exist for every corner (including TYP_25/TYPICAL).
    for corner_dir in (
        "MAX_125/Cworst",
        "WCL_m40/RCworst",
        "TYP_25/TYPICAL",
        "MIN_m40/Cbest",
        "ML_125/RCbest",
    ):
        assert (step.report.dir / corner_dir / STA_POWER_REPORT_FILENAME).is_file()
        assert (
            read_sta_power_summary_json(step.feature.dir / corner_dir / STA_POWER_SUMMARY_FILENAME)
            is not None
        )

    power_step = json.loads(
        (step.feature.dir / "power_analysis.step.json").read_text(encoding="utf-8")
    )
    assert power_step["corner"] == "TYP"
    assert power_step["rc"] == "TYPICAL"
    assert power_step["temp"] == 25
    assert power_step["vcd_used"] is None
    assert power_step["power_summary"]["internal_uw"] == 1000.0
    assert [(c["corner"], c["rc"]) for c in power_step["corners"]] == [
        ("MAX", "Cworst"),
        ("WCL", "RCworst"),
        ("TYP", "TYPICAL"),
        ("MIN", "Cbest"),
        ("ML", "RCbest"),
    ]
    assert power_step["worst_case"] == {
        "max_total_power_mw": 5.0,
        "max_total_corner": "ML_125/RCbest",
        "max_leakage_power_mw": 0.9,
        "max_leakage_corner": "ML_125/RCbest",
        "max_internal_power_mw": 1.5,
        "max_switching_power_mw": 2.6,
    }


def test_power_analysis_fails_closed_when_any_signoff_corner_spef_is_missing(tmp_path, monkeypatch):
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
    workspace, liberty, _sdc, typ_spef = _power_workspace(tmp_path, monkeypatch)
    missing_ml_spef = tmp_path / "gcd_RCbest_125C.spef"
    monkeypatch.setattr(
        ecc_runner,
        "collect_sta_signoff_items",
        lambda _w, _s: [
            {
                "corner": "TYP",
                "temperature": 25,
                "rcx_corner": "TYPICAL",
                "liberty_files": [str(liberty)],
                "spef_file": str(typ_spef),
            },
            {
                "corner": "ML",
                "temperature": 125,
                "rcx_corner": "RCbest",
                "liberty_files": [str(liberty)],
                "spef_file": str(missing_ml_spef),
            },
        ],
    )
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    module: Any = FakePowerModule()

    assert ecc_runner.run_power_analysis(workspace, step, module) is False
    assert all(entry[0] != "init_pw" for entry in module.calls)


def test_power_analysis_isolates_non_nominal_corners_in_subprocesses_for_native_module(
    tmp_path, monkeypatch
):
    from chipcompiler.tools.ecc import power_multicorner

    power_data_dir = tmp_path / "power_analysis_ecc" / "data" / "pw"
    log_dir = tmp_path / "power_analysis_ecc" / "log"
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
    step.log.dir = log_dir

    workspace, liberty, _sdc, typ_spef = _power_workspace(tmp_path, monkeypatch)
    ml_spef = tmp_path / "gcd_RCbest_125C.spef"
    ml_spef.write_text("*SPEF\n", encoding="utf-8")
    config_path = tmp_path / "config" / "sta_ecc.json"
    config_path.parent.mkdir(exist_ok=True)
    config_path.write_text(json.dumps(_multicorner_sta_config()), encoding="utf-8")
    workspace.config["sta"] = config_path
    generate_timing_scripts(workspace)

    monkeypatch.setattr(
        ecc_runner,
        "collect_sta_signoff_items",
        lambda _w, _s: [
            {
                "corner": "TYP",
                "temperature": 25,
                "rcx_corner": "TYPICAL",
                "liberty_files": [str(liberty)],
                "spef_file": str(typ_spef),
            },
            {
                "corner": "ML",
                "temperature": 125,
                "rcx_corner": "RCbest",
                "liberty_files": [str(liberty)],
                "spef_file": str(ml_spef),
            },
        ],
    )
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "save_data", lambda **_kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **_kwargs: None)

    native = Mock()
    native.init_pw.return_value = True
    native.destroy_pw.return_value = True
    module = ECCToolsModule.__new__(ECCToolsModule)
    module.ecc = native
    monkeypatch.setattr(
        module,
        "feature_sammry",
        lambda json_path: Path(json_path).write_text(
            json.dumps({"Instances": {"iopads": {"num": 0}}}),
            encoding="utf-8",
        )
        or True,
    )

    def _run_pw_nominal():
        report_dir = power_data_dir / "power_reporter"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / STA_POWER_REPORT_FILENAME).write_text(POWER_REPORT_TEXT, encoding="utf-8")
        return True

    native.run_pw.side_effect = _run_pw_nominal
    monkeypatch.setattr(
        module, "save_data", lambda path: Path(path).mkdir(parents=True, exist_ok=True)
    )
    monkeypatch.setattr(module, "is_db_data_exists", lambda path: Path(path).is_dir())

    subprocess_calls: list[dict[str, Any]] = []

    def _fake_subprocess(
        _workspace,
        *,
        db_config,
        snapshot,
        corner,
        rc,
        output_dir,
        lib_paths,
        sdc_path,
        spef_path,
        log_path,
    ):
        subprocess_calls.append(
            {
                "db_config": db_config,
                "snapshot_exists": Path(snapshot).is_dir(),
                "corner": corner,
                "rc": rc,
                "output_dir": output_dir,
                "lib_paths": lib_paths,
                "sdc_path": sdc_path,
                "spef_path": spef_path,
                "log_path": log_path,
            }
        )
        report_dir = Path(output_dir) / "power_reporter"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / STA_POWER_REPORT_FILENAME).write_text(
            _format_power_report(1.5, 2.5, 800.0),
            encoding="utf-8",
        )
        return True

    monkeypatch.setattr(power_multicorner, "_run_ipw_subprocess", _fake_subprocess)

    assert ecc_runner.run_power_analysis(workspace, step, module) is True
    # Only the nominal corner ran in-process.
    native.run_pw.assert_called_once_with()
    assert len(subprocess_calls) == 1
    assert subprocess_calls[0]["corner"] == "ML"
    assert subprocess_calls[0]["rc"] == "RCbest"
    assert subprocess_calls[0]["snapshot_exists"] is True
    assert subprocess_calls[0]["log_path"] == log_dir / "pw-corner-ML_125_RCbest.log"


def test_run_ipw_subprocess_fails_closed_on_nonzero_exit(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc import power_multicorner

    class _CrashedProcess:
        def __init__(self, target, args):
            self.target = target
            self.args = args
            self.exitcode = -6

        def start(self):
            return None

        def join(self, timeout=None):
            return None

        def is_alive(self):
            return False

        def terminate(self):
            return None

        def kill(self):
            return None

        def close(self):
            return None

    class _FakeContext:
        def Process(self, target, args):
            return _CrashedProcess(target, args)

    monkeypatch.setattr(power_multicorner.multiprocessing, "get_context", lambda _m: _FakeContext())
    workspace = Workspace(directory=tmp_path)
    out_dir = tmp_path / "pw_corners" / "ML_125" / "RCbest"
    assert (
        power_multicorner._run_ipw_subprocess(
            workspace,
            db_config="",
            snapshot=tmp_path / "snapshot",
            corner="ML",
            rc="RCbest",
            output_dir=out_dir,
            lib_paths=["ml.lib"],
            sdc_path="ml.tcl",
            spef_path="ml.spef",
            log_path=tmp_path / "pw-corner.log",
        )
        is False
    )
