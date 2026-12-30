"""STA and RC extraction through the ECC runner."""

import json
import re
from typing import Any
from unittest.mock import Mock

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
    StateEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.data.types import AnalysisData
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.checklist import EccRcxChecklist
from chipcompiler.tools.ecc.execution import parallel
from test.tools.ecc.fakes import FakeLogger, FakeSubFlow
from test.tools.ecc.power_fakes import FakePowerModule
from test.tools.ecc.sta_requests import sta_config, sta_step_with_request


class FakeSynthesisStaModule(FakePowerModule):
    def close(self):
        self.calls.append(("close", {}))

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


@pytest.mark.parametrize(("configured", "override"), [(True, None), (False, None), (True, False)])
def test_run_sta_without_spef_reads_netlist_and_writes_to_step_report_and_feature(
    tmp_path, monkeypatch, configured, override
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
    config = workspace.config["sta"]
    config.parent.mkdir()
    config.write_text(json.dumps(sta_config(output_sdf=configured)))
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

    assert ecc_runner.run_sta_without_spef(
        workspace, step, output_sdf=override, estimate_power=True
    )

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
        ("feature_sammry", step.data.dir / "timing_context.json"),
        (
            "run_timing",
            {
                "config": str(workspace.config[StepEnum.STA.value]),
                "work_dir": step.data.dir / "sta",
                "report_dir": step.report.dir / "post_synthesis",
                "feature_dir": step.feature.dir / "post_synthesis",
                "lib_paths": [liberty],
                "sdc_path": workspace.directory / "origin/pre_CTS/TYP_25_TYPICAL.tcl",
                "output_sdf": configured if override is None else override,
                "max_paths": 1000,
                "corner": "post_synthesis",
            },
        ),
        (
            "init_pw",
            {
                "output_dir": step.data.dir / "pw",
                "lib_paths": [str(liberty)],
                "sdc_path": workspace.directory / "origin/pre_CTS/TYP_25_TYPICAL.tcl",
                "spef_path": "",
                "replay_geometry_dir": "",
                "reuse_liberty": False,
            },
        ),
        ("run_pw",),
        ("destroy_pw",),
    ]
    summary = step.feature.dir / "post_synthesis" / "power_summary.json"
    assert json.loads(summary.read_text()) == {
        "schema_version": 1,
        "internal_uw": 1000,
        "switching_uw": 2000,
        "dynamic_uw": 3000,
        "leakage_uw": 4,
    }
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


@pytest.mark.parametrize("generated_sdc", [False, True])
@pytest.mark.parametrize("output_sdf", [True, False])
@pytest.mark.parametrize("io_cell_count", [0, 1])
def test_run_sta_uses_matched_report_and_feature_corner_directories(
    tmp_path, monkeypatch, generated_sdc, io_cell_count, output_sdf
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
                "output_sdf": output_sdf,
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
        data=EccData(
            dir=tmp_path / "sta_ecc/data",
            steps={StepEnum.STA.value: tmp_path / "sta_ecc" / "data" / "sta"},
        ),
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
    monkeypatch.setattr(ecc_runner, "create_db_engine", lambda **kwargs: module)
    monkeypatch.setattr(ecc_runner, "save_data", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kwargs: None)

    assert ecc_runner.run_sta(workspace, step) is True
    assert module.calls[-1] == ("close", {})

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
            "output_sdf": output_sdf,
            "reuse_liberty": True,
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
            "output_sdf": output_sdf,
            "reuse_liberty": True,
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
        data=EccData(steps={StepEnum.STA.value: root / "work"}),
        report=EccReport(dir=root / "report"),
        feature=EccFeature(dir=root / "feature", db=db, step=feature),
    )
    local = root / "origin/post_CTS/MAX_125_RCworst.tcl"
    local.parent.mkdir(parents=True)
    local.touch()
    paths = {"MAX": local, "MIN": source}
    items = [
        dict(
            corner=corner, temperature=temp, rcx_corner=rc, liberty_files=[source], spef_file=source
        )
        for corner, temp, rc in [("MAX", 125, "RCworst"), ("MIN", -40, "Cbest")]
    ]
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "_workspace_sta_config_path", lambda _: "sta.json")
    monkeypatch.setattr(parallel, "step_tcl_path", lambda *args, corner, rc: paths[corner])
    monkeypatch.setattr(ecc_runner, "save_data", lambda **kwargs: True)
    monkeypatch.setattr(ecc_runner, "run_analysis", lambda **kwargs: None)
    flow = EngineFlow(workspace)
    timing = {"availability": "available"}

    def check_run(expected):
        module = Mock()
        assert ecc_runner.run_prepared_sta(workspace, step, module, items)
        assert {
            c.kwargs["corner"]: c.kwargs["sdc_path"] for c in module.run_timing.call_args_list
        } == {corner: root / path for corner, path in expected.items()}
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
    step = EccStep(
        name=StepEnum.STA.value,
        data=EccData(dir=tmp_path / "data"),
        feature=EccFeature(db=db_feature),
    )
    module = Mock()
    module.feature_sammry.return_value = False
    monkeypatch.setattr(ecc_runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(ecc_runner, "create_db_engine", lambda **kwargs: module)
    monkeypatch.setattr(ecc_runner, "collect_sta_signoff_items", lambda *_: [{}])
    monkeypatch.setattr(ecc_runner, "_workspace_sta_config_path", lambda _: "sta.json")

    with pytest.raises(RuntimeError, match="Cannot export current EccDB IO-cell count"):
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
