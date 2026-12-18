from pathlib import Path
from unittest.mock import Mock, call

import pytest

from chipcompiler.data import (
    EccStep,
    OriginDesign,
    StepEnum,
    Workspace,
    build_workspace_config_paths,
    create_workspace,
)
from chipcompiler.data.handshake import (
    StepInputs,
    StepRequest,
    UpstreamResponse,
    write_request,
)
from chipcompiler.data.types import AnalysisData, DesignData, DesignState
from chipcompiler.data.workspace import refresh_workspace_config
from chipcompiler.tools.ecc import builder, runner
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc.emir import technology_is_synthetic
from chipcompiler.tools.ecc.signoff_checklist import _step_artifact_items
from chipcompiler.utility import json_read, json_write
from test.flow_fixture import publish_response


def test_emir_default_technology_path_uses_workspace_config_copy(
    tmp_path, minimal_ics55_pdk_factory
):
    fixtures = Path(__file__).resolve().parents[2] / "fixtures"
    workspace = create_workspace(
        directory=tmp_path / "workspace",
        origin_def="",
        origin_verilog=fixtures / "gcd/gcd.v",
        pdk="ics55",
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
        parameters={},
    )

    assert workspace is not None
    config_path = workspace.config[StepEnum.EMIR.value]
    technology_path = Path(json_read(config_path)["technology_file_path"])

    assert technology_path == config_path.parent / "ics55_synthetic.tech"
    assert technology_path.is_file()


@pytest.mark.parametrize("external_ploc", [False, True])
def test_emir_input_overrides_survive_workspace_refresh(
    tmp_path, minimal_ics55_pdk_factory, external_ploc
):
    fixtures = Path(__file__).resolve().parents[2] / "fixtures"
    technology_path = fixtures / "emir/ics55_synthetic.tech"
    template = Path(builder.__file__).parent / "configs" / "defaults" / "emir_ecc.json"
    override = json_read(template) | {
        "technology_file_path": str(technology_path),
        "ploc_file_path": str(tmp_path / "imported grid" / "power.ploc") if external_ploc else "",
        "supply_ground_pins": {"VDD": "VSS", "VDDD": "VSSD"},
        "allow_unmapped_pg_pins": True,
    }
    workspace = create_workspace(
        directory=tmp_path / "workspace",
        origin_def="",
        origin_verilog=fixtures / "gcd/gcd.v",
        pdk="ics55",
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
        parameters={"config_overrides": {"emir": override}},
    )
    assert workspace is not None
    config_path = workspace.config[StepEnum.EMIR.value]
    assert json_read(config_path) == override

    assert json_write(
        config_path,
        {"technology_file_path": "stale-path.tech", "ploc_file_path": "stale-grid.ploc"},
    )
    refresh_workspace_config(workspace)

    assert json_read(config_path) == override


@pytest.fixture
def emir_case(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    workspace.config = build_workspace_config_paths(workspace)
    workspace.config["dir"].mkdir()
    template = Path(builder.__file__).parent / "configs" / "defaults" / "emir_ecc.json"
    config = json_read(template)
    config["technology_file_path"] = str(tmp_path / "process.tech")
    assert json_write(workspace.config[StepEnum.EMIR.value], config)
    step = builder.build_step(
        workspace,
        StepEnum.EMIR.value,
        input_def=tmp_path / "power_analysis_ecc" / "output" / "gcd_power_analysis.def.gz",
        input_verilog=tmp_path / "power_analysis_ecc" / "output" / "gcd_power_analysis.v.gz",
    )
    builder.build_step_space(step)
    write_request(_emir_request(tmp_path, power=True))
    module = Mock(spec=EccDbModule)
    module.init_emir.return_value = True
    module.run_emir.return_value = True
    save_data = Mock(return_value=True)
    monkeypatch.setattr(runner, "is_eda_exist", lambda: True)
    monkeypatch.setattr(runner, "save_data", save_data)
    return workspace, step, module, save_data


def _emir_request(workspace_dir: Path, *, power: bool, pdn: bool = True) -> StepRequest:
    """EMIR's req.json: the grid from post_floorplan and power from power_analysis."""
    upstream: dict[DesignData, UpstreamResponse] = {
        DesignState.FILLED: UpstreamResponse("filler_ecc", None),
    }
    if pdn:
        upstream[DesignState.PDN] = UpstreamResponse("04_post_floorplan_ecc", None)
    if power:
        upstream[AnalysisData.POWER] = publish_response(workspace_dir, "power_analysis_ecc")
    return StepRequest(
        workspace_directory=workspace_dir,
        step=StepEnum.EMIR.value,
        tool="ecc",
        step_directory="emir_ecc",
        attempt_id="attempt-emir",
        inputs=StepInputs(),
        design_source=UpstreamResponse("power_analysis_ecc", None),
        upstream=upstream,
        final_step=False,
        layout_image=False,
    )


def write_native_emir_reports(step, *files: str) -> None:
    reporter_dir = step.data.steps[StepEnum.EMIR.value] / "emir_reporter"
    for relative_path in files:
        report_path = reporter_dir / relative_path
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(relative_path)


@pytest.mark.parametrize("external_ploc", [False, True])
@pytest.mark.parametrize("upstream_pdn", [False, True])
@pytest.mark.parametrize("supply_returns", [{}, {"VDD": "VSS", "VDDD": "VSSD"}])
@pytest.mark.parametrize("allow_unmapped_pg_pins", [False, True])
def test_emir_dispatch_loads_ipw_power_and_preserves_downstream_outputs(
    emir_case, external_ploc, upstream_pdn, supply_returns, allow_unmapped_pg_pins
):
    workspace, step, module, save_data = emir_case
    pdn_directory = "04_post_floorplan_ecc" if upstream_pdn else "post_floorplan_ecc"
    ploc_path = workspace.directory / pdn_directory / "data" / "fp" / "pdn_generator" / "power.ploc"
    config_path = workspace.config[StepEnum.EMIR.value]
    config = json_read(config_path)
    config["supply_ground_pins"] = supply_returns
    config["allow_unmapped_pg_pins"] = allow_unmapped_pg_pins
    if external_ploc:
        ploc_path = str(workspace.directory.parent / "imported grid" / "power.ploc")
        config["ploc_file_path"] = ploc_path
    assert json_write(config_path, config)
    write_request(_emir_request(workspace.directory, power=True, pdn=upstream_pdn))
    write_native_emir_reports(step, "ir.rpt")

    assert runner.run_step(workspace, step, module) is True

    assert module.method_calls == [
        call.update_step_paths(output_dir=step.data.dir, feature_dir=step.feature.dir),
        call.init_emir(
            output_dir=workspace.directory / "emir_ecc" / "data" / "emir",
            power=(
                workspace.directory
                / "power_analysis_ecc"
                / "data"
                / "pw"
                / "power_reporter"
                / "power.tsv"
            ),
            technology_file_path=str(workspace.directory / "process.tech"),
            ploc_file_path=Path(ploc_path),
            spef_path="",
            supply_ground_pins=supply_returns,
            allow_unmapped_pg_pins=allow_unmapped_pg_pins,
        ),
        call.run_emir(),
        call.destroy_emir(),
    ]
    save_data.assert_called_once_with(
        workspace=workspace, step=step, ecc_module=module, feature_step=False, reuse_inputs=False
    )
    persisted = json_read(step.subflow.path)
    assert [(item["name"], item["state"]) for item in persisted["steps"]] == [
        ("load data", "Success"),
        ("run EMIR", "Success"),
        ("save data", "Success"),
    ]


def test_emir_placeholder_does_not_run_native_analysis(emir_case, caplog, monkeypatch):
    import shlex

    workspace, step, module, save_data = emir_case
    template = Path(builder.__file__).parent / "configs" / "defaults" / "emir_ecc.json"
    assert json_write(workspace.config[StepEnum.EMIR.value], json_read(template))
    monkeypatch.setattr(workspace.logger.logger, "propagate", True)

    assert runner.run_step(workspace, step, module) is False

    workspace_arg = shlex.quote(str(workspace.directory.resolve()))
    assert (
        f"ecc param set emir.technology_file_path <path> --workspace {workspace_arg}" in caplog.text
    )
    assert "Edit -> Config -> EMIR" in caplog.text
    assert module.method_calls == []
    save_data.assert_not_called()
    assert [(item["name"], item["state"]) for item in step.subflow.steps] == [
        ("load data", "Unstart"),
        ("run EMIR", "Incomplete"),
        ("save data", "Unstart"),
    ]


def test_emir_synthetic_technology_warns_and_runs(emir_case, caplog, monkeypatch):
    import shlex

    workspace, step, module, _ = emir_case
    technology_path = Path(__file__).resolve().parents[2] / "fixtures/emir/ics55_synthetic.tech"
    config_path = workspace.config[StepEnum.EMIR.value]
    config = json_read(config_path)
    config["technology_file_path"] = str(technology_path)
    assert json_write(config_path, config)
    monkeypatch.setattr(workspace.logger.logger, "propagate", True)
    write_native_emir_reports(step, "ir.rpt")

    assert runner.run_step(workspace, step, module) is True

    module.run_emir.assert_called_once_with()
    workspace_arg = shlex.quote(str(workspace.directory.resolve()))
    expected_cmd = f"ecc param set emir.technology_file_path <path> --workspace {workspace_arg}"
    assert any(
        record.levelname == "WARNING"
        and "synthetic test data (ics55_synthetic.tech)" in record.message
        and "cannot support foundry signoff" in record.message
        and expected_cmd in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize("failed_method", ["init_emir", "run_emir"])
def test_emir_native_failure_releases_resources_without_saving(emir_case, failed_method):
    workspace, step, module, save_data = emir_case
    getattr(module, failed_method).return_value = False

    assert runner.run_step(workspace, step, module) is False

    assert module.destroy_emir.call_count == (failed_method == "run_emir")
    assert module.run_emir.call_count == (failed_method == "run_emir")
    save_data.assert_not_called()
    assert [(item["name"], item["state"]) for item in step.subflow.steps] == [
        ("load data", "Success"),
        ("run EMIR", "Incomplete"),
        ("save data", "Unstart"),
    ]


@pytest.mark.parametrize("failed_method", ["init_emir", "run_emir"])
def test_emir_exception_releases_resources_and_marks_failure(emir_case, failed_method):
    workspace, step, module, save_data = emir_case
    getattr(module, failed_method).side_effect = RuntimeError("native failure")

    with pytest.raises(RuntimeError, match="native failure"):
        runner.run_step(workspace, step, module)

    assert module.destroy_emir.call_count == (failed_method == "run_emir")
    save_data.assert_not_called()
    assert [(item["name"], item["state"]) for item in step.subflow.steps] == [
        ("load data", "Success"),
        ("run EMIR", "Incomplete"),
        ("save data", "Unstart"),
    ]


def test_emir_save_failure_is_not_success(emir_case):
    workspace, step, module, save_data = emir_case
    save_data.return_value = False

    assert runner.run_step(workspace, step, module) is False

    assert [(item["name"], item["state"]) for item in step.subflow.steps] == [
        ("load data", "Success"),
        ("run EMIR", "Success"),
        ("save data", "Incomplete"),
    ]


def test_emir_publishes_native_reports_after_save(emir_case):
    workspace, step, _module, _save_data = emir_case
    write_native_emir_reports(step, "ir.rpt", "gcd.em.worst", "nested/res_network.rpt")

    assert runner.run_step(workspace, step, _module) is True

    assert (step.report.dir / "ir.rpt").read_text() == "ir.rpt"
    assert (step.report.dir / "gcd.em.worst").read_text() == "gcd.em.worst"
    assert (step.report.dir / "nested" / "res_network.rpt").read_text() == "nested/res_network.rpt"
    assert [(item["name"], item["state"]) for item in step.subflow.steps] == [
        ("load data", "Success"),
        ("run EMIR", "Success"),
        ("save data", "Success"),
    ]


def test_emir_missing_native_reports_does_not_change_save_result(emir_case):
    workspace, step, _module, _save_data = emir_case

    assert runner.run_step(workspace, step, _module) is True

    assert [(item["name"], item["state"]) for item in step.subflow.steps] == [
        ("load data", "Success"),
        ("run EMIR", "Success"),
        ("save data", "Success"),
    ]


@pytest.mark.parametrize("supply_returns", [{}, {"VDD": "VSS", "VDDD": "VSSD"}])
@pytest.mark.parametrize("allow_unmapped_pg_pins", [False, True])
def test_emir_wrapper_forwards_paths_and_uses_ifp_supply_file(
    tmp_path, supply_returns, allow_unmapped_pg_pins
):
    from chipcompiler.tools.ecc.eccdb_module import thread_budget

    database = Mock()
    module = EccDbModule(database)
    assert module.init_emir(
        tmp_path / "emir",
        tmp_path / "power.tsv",
        tmp_path / "process.tech",
        tmp_path / "power.ploc",
        supply_ground_pins=supply_returns,
        allow_unmapped_pg_pins=allow_unmapped_pg_pins,
    )
    assert module.run_emir()
    assert module.destroy_emir()
    database.run_emir.assert_called_once_with(
        options={
            "power": str(tmp_path / "power.tsv"),
            "temp_directory_path": str(tmp_path / "emir"),
            "technology_file_path": str(tmp_path / "process.tech"),
            "ploc_files": [str(tmp_path / "power.ploc")],
            "supply_ground_pins": supply_returns,
            "allow_unmapped_pg_pins": allow_unmapped_pg_pins,
            "thread_number": thread_budget(default=128),
        }
    )


def test_emir_without_an_upstream_power_analysis_fails_before_native_init(emir_case, tmp_path):
    workspace, step, module, _save_data = emir_case
    write_request(_emir_request(tmp_path, power=False))

    with pytest.raises(ValueError, match="no power analysis"):
        runner.run_step(workspace, step, module)

    module.init_emir.assert_not_called()


def test_emir_reads_the_typical_spef_a_derived_workspace_inherited(emir_case):
    from chipcompiler.data.step import StepDirectories
    from chipcompiler.tools.ecc import emir

    workspace, step, _module, _save_data = emir_case
    assert json_write(
        workspace.config[StepEnum.STA.value],
        {
            "liberty": [{"corner": "TYP", "temperature": 25, "path": ["typ.lib"]}],
            "signoff": [{"TYP": ["TYPICAL"]}],
        },
    )
    inherited = StepDirectories.of(workspace).path(StepEnum.RCX.value) / "output"
    inherited.mkdir(parents=True)
    (inherited / "gcd_TYPICAL_25C.spef").write_text("*SPEF\n", encoding="utf-8")

    assert emir._typical_spef_path(workspace, step, runner) == str(
        inherited / "gcd_TYPICAL_25C.spef"
    )


def test_emir_reads_the_power_analysis_a_derived_workspace_inherited(emir_case, tmp_path):
    from chipcompiler.data.step import StepDirectories
    from chipcompiler.tools.ecc import emir
    from chipcompiler.tools.ecc.power_artifacts import power_dataset_path

    workspace, step, _module, _save_data = emir_case
    write_request(_emir_request(tmp_path, power=False))
    inherited = StepDirectories.of(workspace).path(StepEnum.POWER_ANALYSIS.value)
    power_dataset_path(inherited).parent.mkdir(parents=True)
    power_dataset_path(inherited).write_text("# mode=average\n", encoding="utf-8")

    # The grid from the post_floorplan step req.json names, power from the inherited run.
    assert emir._upstream_directories(workspace, step) == (
        workspace.directory / "04_post_floorplan_ecc",
        power_dataset_path(inherited),
    )


def test_emir_publishes_spatial_result_only_after_new_geometry_is_saved(emir_case):
    workspace, step, module, save_data = emir_case
    assert step.output.dir is not None
    manifest = step.output.dir / "geometry/geometry.manifest"
    step.output.geometry_manifest = manifest
    payload = {
        "schema": "ecos.emir.ir.v1",
        "coordinate_unit": "dbu",
        "dbu_per_micron": 1000,
        "views": [],
    }

    def analyze():
        path = step.data.steps[StepEnum.EMIR.value] / "emir_reporter/ir_drop.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        assert json_write(path, payload)
        return True

    def save(**_kwargs):
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("dbu_per_micron=1000\n")
        return True

    module.run_emir.side_effect = analyze
    save_data.side_effect = save
    assert runner.run_step(workspace, step, module) is True
    published = json_read(manifest.parent / "ir/ir_drop.json")
    assert published.pop("geometry_manifest_sha256")
    assert published == payload
    assert json_read(step.report.dir / "ir_drop.json") == payload


@pytest.mark.parametrize("success", [True, False])
def test_emir_discards_stale_reports_before_analysis_without_geometry(emir_case, success):
    workspace, step, module, _save_data = emir_case
    step.output.geometry_manifest = None
    write_native_emir_reports(step, "ir_drop.json")
    reporter = step.data.steps[StepEnum.EMIR.value] / "emir_reporter"

    def analyze():
        assert not (reporter / "ir_drop.json").exists()
        return success

    module.run_emir.side_effect = analyze
    assert runner.run_step(workspace, step, module) is success
    module.run_emir.assert_called_once_with()


def test_emir_failed_rerun_removes_previous_spatial_result(emir_case):
    workspace, step, module, _save_data = emir_case
    assert step.output.dir is not None
    target = step.output.dir / "ir/ir_drop.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("stale")
    write_native_emir_reports(step, "ir_drop.json")
    module.init_emir.return_value = False
    assert runner.run_step(workspace, step, module) is False
    assert not target.exists()
    assert not (step.data.steps[StepEnum.EMIR.value] / "emir_reporter/ir_drop.json").exists()


def test_emir_technology_placeholder_is_detected(tmp_path):
    assert technology_is_synthetic(tmp_path / "ics55_synthetic.tech")
    assert not technology_is_synthetic("/foundry/ics55_tech.tf")
    assert not technology_is_synthetic("")


def test_emir_checklist_marks_placeholder_data_and_exploratory_supply(tmp_path):
    config_path = tmp_path / "emir_ecc.json"
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        config={StepEnum.EMIR.value: config_path},
    )
    step = EccStep(name=StepEnum.EMIR.value)

    json_write(
        config_path,
        {
            "technology_file_path": str(tmp_path / "ics55_synthetic.tech"),
            "allow_unmapped_pg_pins": True,
        },
    )
    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}
    assert items["quality.emir.technology"]["state"] == "warning"
    assert "not foundry signoff data" in items["quality.emir.technology"]["summary"]
    assert items["quality.emir.supply_coverage"]["state"] == "warning"

    json_write(
        config_path,
        {"technology_file_path": "/foundry/ics55_tech.tf", "allow_unmapped_pg_pins": False},
    )
    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}
    assert items["quality.emir.technology"]["state"] == "pass"
    assert items["quality.emir.supply_coverage"]["state"] == "pass"


def test_completed_emir_saves_measured_qor(emir_case):
    workspace, step, module, _ = emir_case
    native = step.data.steps["emir"] / "emir_reporter"
    native.mkdir(parents=True, exist_ok=True)
    (native / "ir.rpt").write_text("0.9 1.0 pin net\n")
    (native / "em_summary.csv").write_text(
        "violations,evaluated,applicable,coverage_percent\n1,2,2,100\n"
    )
    assert runner.run_step(workspace, step, module)
    payload = json_read(step.analysis.qor_metrics)
    assert {metric["id"]: metric["value"] for metric in payload["metrics"]} == {
        "emir_ir_drop_ratio": 0.1,
        "emir_em_violation_count": 1,
        "emir_em_applicable": 2,
        "emir_em_evaluated": 2,
        "emir_em_coverage_percent": 100,
        "emir_exploratory": 0,
        "emir_technology_is_synthetic": 0,
    }
    from chipcompiler.tools.ecc.metrics import build_metrics_emir

    assert build_metrics_emir(workspace, step)
    assert json_read(step.analysis.qor_metrics)["metrics"] == payload["metrics"]


def test_emir_publishes_hotspots_and_coverage_separately_from_metrics(emir_case, monkeypatch):
    workspace, step, module, _ = emir_case
    native = step.data.steps["emir"] / "emir_reporter"
    native.mkdir(parents=True, exist_ok=True)
    (native / "ir.rpt").write_text(
        "# iEMIR static IR report\n# EXPLORATORY: unmapped PG pins allowed\n"
        "0.125000000  0.000000000  VSS (  1100.700, 196.200) MET1\n"
        "0.750000000  1.000000000  VDD (   901.500, 817.200) MET2\n"
    )
    (native / "em.rpt").write_text(
        "MET1  (411.800,550.800 412.100,550.800)\t0.30727%\t9.218102e-07  VDD  0.3  0.000\n"
        "via VIA12 (413.100,551.000)\t111.25% 2.1e-03 VSS  (0,0 0.2,0.2) up  0.000\n"
        "MET3 (0,0 1,1) N/A 1.0 VDD 0.5 0.000\n"
    )
    (native / "em_summary.csv").write_text(
        "applicable,evaluated,no_rule,invalid_input,excluded,violations,coverage_percent,threshold_percent\n"
        "4,3,1,0,0,1,75,99.5\n"
    )
    (native / "supply_coverage.rpt").write_text(
        "allow_unmapped_pg_pins 0\ntotal_explicit_supply_power_w 0.002\n"
        "power_side_analyzed_w 0.0015\nincomplete_supply_power_w 5e-04\n"
        "unmapped_power_current_a 2e-05\nunmapped_ground_current_a 3e-05\n"
        "supplies_without_both_contacts 2\n"
    )
    from chipcompiler.tools.ecc import metrics as metrics_module

    save = Mock(wraps=metrics_module.save_step_metrics)
    monkeypatch.setattr(metrics_module, "save_step_metrics", save)
    assert runner.run_step(workspace, step, module)
    measurements = {"emir_ir_drop_ratio": 0.25, "emir_em_violation_count": 1}
    assert save.call_args.args[2].data == measurements
    feature = json_read(step.feature.step)["emir"]
    assert feature == {
        **measurements,
        "ir_worst_nets": feature["top_ir_hotspots"],
        "ground_reference_v": 1.0,
        "technology_is_synthetic": False,
        "exploratory": True,
        "supply_coverage": {
            "allow_unmapped_pg_pins": False,
            "total_explicit_supply_power_w": 0.002,
            "power_side_analyzed_w": 0.0015,
            "incomplete_supply_power_w": 0.0005,
            "coverage_percent": 75.0,
            "unmapped_power_current_a": 2e-05,
            "unmapped_ground_current_a": 3e-05,
            "supplies_without_both_contacts": 2,
        },
        "em_summary": {
            "applicable": 4,
            "evaluated": 3,
            "no_rule": 1,
            "invalid_input": 0,
            "excluded": 0,
            "violations": 1,
            "coverage_percent": 75.0,
            "threshold_percent": 99.5,
        },
        "top_ir_hotspots": [
            {
                "voltage_v": 0.75,
                "ideal_voltage_v": 1.0,
                "drop_mv": 250.0,
                "drop_percent": 25.0,
                "net": "VDD",
                "x_um": 901.5,
                "y_um": 817.2,
                "layer": "MET2",
            },
            {
                "voltage_v": 0.125,
                "ideal_voltage_v": 0.0,
                "drop_mv": 125.0,
                "drop_percent": 12.5,
                "net": "VSS",
                "x_um": 1100.7,
                "y_um": 196.2,
                "layer": "MET1",
            },
        ],
        "top_em_hotspots": [
            {
                "kind": "via",
                "layer": "VIA12",
                "em_ratio_percent": 111.25,
                "current_a": 0.0021,
                "net": "VSS",
                "width_um": None,
                "x1_um": 413.1,
                "y1_um": 551.0,
                "x2_um": None,
                "y2_um": None,
            },
            {
                "kind": "wire",
                "layer": "MET1",
                "em_ratio_percent": 0.30727,
                "current_a": 9.218102e-07,
                "net": "VDD",
                "width_um": 0.3,
                "x1_um": 411.8,
                "y1_um": 550.8,
                "x2_um": 412.1,
                "y2_um": 550.8,
            },
        ],
    }


def test_emir_limits_unsorted_hotspots_and_handles_missing_nominal_supply(tmp_path):
    from chipcompiler.tools.ecc.emir_artifacts import emir_feature_summary

    (tmp_path / "ir.rpt").write_text("".join(f"-{n}e-3 0 VSS (0,0) M1\n" for n in range(25)))
    (tmp_path / "em.rpt").write_text(
        "".join(f"M2 (0,0 0,1) {n}% 1e-6 VSS 0.1 0\n" for n in range(25))
    )
    data = emir_feature_summary(tmp_path, technology_is_synthetic=True, allow_unmapped_pg_pins=True)
    assert data["exploratory"] and data["technology_is_synthetic"]
    assert [row["drop_mv"] for row in data["top_ir_hotspots"]] == pytest.approx(
        list(range(24, 4, -1))
    )
    assert all(row["drop_percent"] is None for row in data["top_ir_hotspots"])
    assert [row["em_ratio_percent"] for row in data["top_em_hotspots"]] == list(range(24, 4, -1))


def test_emir_unevaluated_violations_are_not_reported_as_clean(emir_case):
    workspace, step, module, _ = emir_case
    native = step.data.steps["emir"] / "emir_reporter"
    native.mkdir(parents=True, exist_ok=True)
    (native / "em_summary.csv").write_text(
        "violations,evaluated,applicable,coverage_percent\n0,0,2,0\n"
    )

    assert runner.run_step(workspace, step, module)
    feature = json_read(step.feature.step)["emir"]
    assert feature["emir_em_violation_count"] is None
    assert feature["emir_ir_drop_ratio"] is None
    assert feature["em_summary"]["evaluated"] == 0


def test_emir_metrics_write_failure_marks_save_incomplete(emir_case, monkeypatch):
    workspace, step, module, _ = emir_case
    monkeypatch.setattr(
        "chipcompiler.tools.ecc.metrics.save_step_metrics", Mock(return_value=False)
    )
    analyze = Mock()
    monkeypatch.setattr(runner, "run_analysis", analyze)

    assert not runner.run_step(workspace, step, module)
    assert step.subflow.steps[-1]["state"] == "Incomplete"
    analyze.assert_not_called()


def test_publish_emir_reports_removes_stale_legacy_and_window_artifacts(tmp_path):
    from chipcompiler.tools.ecc.emir_artifacts import publish_emir_reports

    data_dir = tmp_path / "data"
    reporter_dir = data_dir / "emir_reporter"
    reporter_dir.mkdir(parents=True)
    (reporter_dir / "ir.rpt").write_text("0.98 1.0 VDD (0,0) MET1\n")
    (reporter_dir / "ir-0-0.gdisplay").write_bytes(b"ECOSDSP1")

    report_dir = tmp_path / "report"
    report_dir.mkdir()
    (report_dir / "gcd.ir.worst").write_text("0.50 1.0 VDD (0,0) MET1\n")
    (report_dir / "ir_windows.tsv").write_text("stale window\n")

    publish_emir_reports(data_dir, report_dir)

    assert (report_dir / "ir.rpt").is_file()
    assert not (report_dir / "gcd.ir.worst").exists()
    assert not (report_dir / "ir_windows.tsv").exists()


def test_emir_rerun_missing_reports_does_not_reuse_previous_measurements(emir_case):
    workspace, step, module, _ = emir_case
    native = step.data.steps["emir"] / "emir_reporter"
    native.mkdir(parents=True, exist_ok=True)
    (native / "ir.rpt").write_text("0.98 1.0 VDD (0,0) MET1\n")
    (native / "em.rpt").write_text("MET1 (0,0 0,1) 10% 1e-6 VDD 0.1 0\n")
    (native / "em_summary.csv").write_text(
        "violations,evaluated,applicable,coverage_percent\n1,2,2,100\n"
    )
    assert runner.run_step(workspace, step, module)
    assert json_read(step.feature.step)["emir"]["emir_em_violation_count"] == 1
    (step.report.dir / "other.rpt").write_text("unrelated")
    (native / "ir.rpt").write_text("0.95 1.0 VDD (0,0) MET1\n")

    assert runner.run_step(workspace, step, module)
    feature = json_read(step.feature.step)["emir"]
    assert feature["emir_ir_drop_ratio"] == 0.05
    assert feature["emir_em_violation_count"] is None
    assert feature["top_em_hotspots"] == []
    assert not (step.report.dir / "em_summary.csv").exists()
    assert not (step.report.dir / "em.rpt").exists()
    assert (step.report.dir / "other.rpt").read_text() == "unrelated"


def test_emir_partial_report_move_keeps_current_native_measurements(emir_case, monkeypatch):
    from chipcompiler.tools.ecc import emir_artifacts

    workspace, step, module, _ = emir_case
    native = step.data.steps["emir"] / "emir_reporter"
    native.mkdir(parents=True, exist_ok=True)
    (native / "ir.rpt").write_text("0.9 1.0 VDD (0,0) MET1\n")
    (native / "em_summary.csv").write_text(
        "violations,evaluated,applicable,coverage_percent\n1,2,2,100\n"
    )
    move = emir_artifacts.move_file_atomic

    def fail_after_first_file(source, target):
        if source.name == "ir.rpt":
            raise OSError("disk full")
        move(source, target)

    monkeypatch.setattr(emir_artifacts, "move_file_atomic", fail_after_first_file)
    assert runner.run_step(workspace, step, module)
    assert workspace._runtime_publication_degraded
    assert (step.report.dir / "em_summary.csv").is_file()
    assert (native / "ir.rpt").is_file()
    feature = json_read(step.feature.step)["emir"]
    assert feature["emir_ir_drop_ratio"] == 0.1
    assert feature["emir_em_violation_count"] == 1
