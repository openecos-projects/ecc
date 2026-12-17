"""Runtime selection of workspace-owned pre/post-CTS constraints."""

import json
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest
import tomli_w

from chipcompiler.data import PDK, OriginDesign, Parameters, StepEnum, Workspace
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepInputs,
    StepRequest,
    StepResponse,
    UpstreamResponse,
    write_request,
    write_response,
)
from chipcompiler.data.types import AnalysisData, DesignState
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts, timing_scenarios
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context, step_tcl_path
from test.flow_fixture import publish_response

_STA_CONFIGS_DIR = Path(__file__).resolve().parents[3] / "chipcompiler/tools/ecc/configs"


def _default_sta_config():
    return tool_config(_STA_CONFIGS_DIR, "sta_ecc.json", PDK(name="ics55", version="v2"))


@pytest.fixture
def timing_workspace(tmp_path):
    config = _default_sta_config()
    for library in config["liberty"]:
        library["path"] = [str(tmp_path / Path(path).name) for path in library["path"]]
        for path in library["path"]:
            Path(path).touch()
    config_path = tmp_path / "config" / "sta_ecc.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps(config))
    origin = tmp_path / "origin"
    origin.mkdir()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(
            name="ics55", version="v2", libs=[Path(path) for path in config["liberty"][0]["path"]]
        ),
        config={StepEnum.STA.value: config_path},
        parameters=Parameters(data={"clock": "clk", "frequency_max": 100}),
    )
    generate_timing_scripts(workspace)
    return workspace


@pytest.fixture
def native_module():
    module = Mock(spec=ECCToolsModule)

    def export(json_path):
        json_path.write_text(json.dumps({"Instances": {"iopads": {"num": 0}}}))
        return True

    module.feature_sammry.side_effect = export
    return module


@pytest.mark.parametrize("io_cells", [0, 2])
def test_stage_selection_reuses_resolved_constraints(timing_workspace, io_cells):
    workspace = timing_workspace
    module = Mock(spec=ECCToolsModule)

    def export(json_path):
        json_path.write_text(json.dumps({"Instances": {"iopads": {"num": io_cells}}}))
        return True

    module.feature_sammry.side_effect = export
    generate_timing_scripts(workspace, has_io_cells=io_cells > 0)
    files = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in (workspace.directory / "origin").rglob("*.tcl")
    }
    for name, phase_dir in (
        (StepEnum.SYNTHESIS, "pre_CTS"),
        (StepEnum.PRE_FLOORPLAN, "pre_CTS"),
        (StepEnum.CTS, "pre_CTS"),
        (StepEnum.ROUTING, "post_CTS"),
        (StepEnum.POWER_ANALYSIS, "post_CTS"),
        (StepEnum.HARDEN, "post_CTS"),
    ):
        step = build_step(workspace, name.value, input_def=None, input_verilog=None)
        build_step_space(step)
        prepare_timing_context(workspace, step, module)
        assert (
            step_tcl_path(workspace, step)
            == workspace.directory / "origin" / phase_dir / "TYP_25_TYPICAL.tcl"
        )
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files} == files
    module.close.assert_not_called()


@pytest.mark.parametrize("io_cells", [0, 2])
def test_native_preparation_resolves_current_io_branch(timing_workspace, io_cells):
    workspace = timing_workspace
    module = Mock(spec=ECCToolsModule)

    def export(json_path):
        json_path.write_text(json.dumps({"Instances": {"iopads": {"num": io_cells}}}))
        return True

    module.feature_sammry.side_effect = export
    step = build_step(workspace, StepEnum.CTS.value, input_def=None, input_verilog=None)
    build_step_space(step)
    generate_timing_scripts(workspace, has_io_cells=not bool(io_cells))
    prepare_timing_context(workspace, step, module)
    actual = {path: path.read_bytes() for path in (workspace.directory / "origin").rglob("*.tcl")}
    generate_timing_scripts(workspace, has_io_cells=bool(io_cells))
    assert actual == {path: path.read_bytes() for path in actual}


def test_native_probe_is_closed_and_failed_export_never_reuses_old_count(
    timing_workspace, native_module, monkeypatch
):
    step = build_step(
        timing_workspace, StepEnum.PRE_FLOORPLAN.value, input_def=None, input_verilog=None
    )
    build_step_space(step)
    monkeypatch.setattr(runner, "create_db_engine", lambda *_args: native_module)
    prepare_timing_context(timing_workspace, step)
    native_module.close.assert_called_once()
    native_module.feature_sammry.side_effect = None
    native_module.feature_sammry.return_value = False
    with pytest.raises(RuntimeError, match="Cannot export current iDB IO-cell count"):
        prepare_timing_context(timing_workspace, step)
    assert native_module.close.call_count == 2


@pytest.mark.parametrize("suffix", [".sdc", ".tcl"])
@pytest.mark.parametrize(
    ("step_name", "phase"),
    [
        (StepEnum.PREPLACE, "pre_CTS"),
        (StepEnum.CTS, "pre_CTS"),
        (StepEnum.ROUTING, "post_CTS"),
        (StepEnum.STA, "post_CTS"),
        (StepEnum.POWER_ANALYSIS, "post_CTS"),
    ],
)
def test_external_timing_inputs_select_phase_after_native_probe(
    timing_workspace, native_module, suffix, step_name, phase
):
    workspace = timing_workspace
    custom = workspace.directory / f"custom{suffix}"
    from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE

    values = tomllib.loads(SDC_INPUT_TEMPLATE)
    values["primary_clocks"] = "create_clock -name FAST -period 10 [get_ports fast_clk]\n"
    contents = tomli_w.dumps(values)
    custom.write_text(contents)
    workspace.parameters.data.update(SdcInputs.from_file(custom).parameters())
    workspace.config.clear()
    step = build_step(workspace, step_name.value, input_def=None, input_verilog=None)
    build_step_space(step)
    generate_timing_scripts(workspace)
    prepare_timing_context(workspace, step, native_module)
    expected = workspace.directory / "origin" / phase / "TYP_25_TYPICAL.tcl"
    assert step_tcl_path(workspace, step) == expected
    assert expected.is_file()
    assert custom.read_text() == contents
    assert 'set clk_port_name "fast_clk"' in expected.read_text()
    native_module.feature_sammry.assert_called_once()


def test_final_sta_selects_each_actual_corner(timing_workspace):
    step = build_step(timing_workspace, StepEnum.STA.value, input_def=None, input_verilog=None)
    for scenario in timing_scenarios(timing_workspace):
        path = step_tcl_path(timing_workspace, step, corner=scenario.corner, rc=scenario.rc)
        assert path is not None
        assert path.parent == timing_workspace.directory / "origin/post_CTS"
        assert f'set corner "{scenario.corner}"' in path.read_text()
        assert f'set rc_para "{scenario.rc}"' in path.read_text()


@pytest.mark.parametrize(
    ("step_name", "phase"),
    [(StepEnum.CTS, "pre_CTS"), (StepEnum.STA, "post_CTS"), (StepEnum.POWER_ANALYSIS, "post_CTS")],
)
def test_legacy_full_sdc_uses_phase_wrapper_without_native_io_probe(
    timing_workspace, native_module, step_name, phase
):
    workspace = timing_workspace
    source = workspace.directory / "origin" / "legacy.sdc"
    contents = "create_clock -name USER -period 8 [get_ports clk]\n"
    source.write_text(contents)
    workspace.pdk.sdc = source
    step = build_step(workspace, step_name.value, input_def=None, input_verilog=None)
    build_step_space(step)

    prepare_timing_context(workspace, step, native_module)

    assert native_module.mock_calls == []
    paths = {
        step_tcl_path(workspace, step, corner=scenario.corner, rc=scenario.rc)
        for scenario in timing_scenarios(workspace)
    }
    assert paths == {workspace.directory / "origin" / phase / "legacy.sdc.ecc.tcl"}
    assert source.read_text() == contents
    assert workspace.pdk.sdc == source


def test_custom_sta_selection_preserves_typical_consumers_and_custom_scenarios(timing_workspace):
    workspace = timing_workspace
    config_path = workspace.config["sta"]
    config = json.loads(config_path.read_text())
    max_library = next(item for item in config["liberty"] if item["corner"] == "MAX")
    config["liberty"] = [{**max_library, "temperature": 85}]
    config["signoff"] = [{"MAX": ["Cworst", "RCbest"]}]
    config_path.write_text(json.dumps(config))
    config_before = config_path.read_bytes()
    generate_timing_scripts(workspace)

    step = build_step(workspace, StepEnum.STA.value, input_def=None, input_verilog=None)
    assert step.directory is not None
    # STA reads its parasitics from the RCX step its req.json names.
    write_request(
        StepRequest(
            workspace_directory=workspace.directory,
            step=StepEnum.STA.value,
            tool="ecc",
            step_directory=step.directory.name,
            attempt_id="attempt-sta",
            inputs=StepInputs(),
            design_source=None,
            upstream={
                AnalysisData.PARASITICS: publish_response(
                    workspace.directory,
                    "rcx_ecc",
                    spefs=("gcd_Cworst_85C.spef", "gcd_RCbest_85C.spef"),
                )
            },
            final_step=False,
            layout_image=False,
        )
    )
    items = runner.collect_sta_signoff_items(workspace, step)
    assert [(item["corner"], item["temperature"], item["rcx_corner"]) for item in items] == [
        ("MAX", 85, "Cworst"),
        ("MAX", 85, "RCbest"),
    ]
    paths = [
        step_tcl_path(workspace, step, corner=item["corner"], rc=item["rcx_corner"])
        for item in items
    ]
    assert paths == [
        workspace.directory / "origin/post_CTS/MAX_85_Cworst.tcl",
        workspace.directory / "origin/post_CTS/MAX_85_RCbest.tcl",
    ]
    assert all(path is not None and path.is_file() for path in paths)

    # The workspace no longer declares TYP, so default consumers follow its
    # own first scenario rather than a corner name its config dropped.
    for name, phase in ((StepEnum.PREPLACE, "pre_CTS"), (StepEnum.HARDEN, "post_CTS")):
        step = build_step(workspace, name.value, input_def=None, input_verilog=None)
        default = step_tcl_path(workspace, step)
        assert default == workspace.directory / "origin" / phase / "MAX_85_Cworst.tcl"
        assert default is not None and default.is_file()
    assert config_path.read_bytes() == config_before


@pytest.mark.parametrize("record", [False, True])
@pytest.mark.parametrize("snapshot", ["saved", "failed", "missing", "exception"])
def test_harden_uses_typical_signoff_item_for_lib_spef_and_sdc(
    timing_workspace, native_module, monkeypatch, record, snapshot
):
    workspace = timing_workspace
    config_path = workspace.config[StepEnum.STA.value]
    config = json.loads(config_path.read_text())
    config["signoff"] = [{"MAX": ["Cworst"]}, {"TYP": ["TYPICAL"]}]
    config_path.write_text(json.dumps(config))
    workspace.pdk.mapping_file = workspace.directory / "layer.map"
    step = build_step(workspace, StepEnum.HARDEN.value, input_def=None, input_verilog=None)
    build_step_space(step)
    assert step.directory is not None
    write_request(
        StepRequest(
            workspace_directory=workspace.directory,
            step=StepEnum.HARDEN.value,
            tool="ecc",
            step_directory=step.directory.name,
            attempt_id="attempt-harden",
            inputs=StepInputs(),
            design_source=None,
            upstream={
                AnalysisData.PARASITICS: publish_response(
                    workspace.directory,
                    "rcx_ecc",
                    spefs=("gcd_Cworst_125C.spef", "gcd_TYPICAL_25C.spef"),
                )
            },
            final_step=False,
            layout_image=False,
        )
    )
    # Rerun a workspace from the version that recorded save data as mandatory.
    runner.EccSubFlow(workspace, step)
    subflow_path = step.subflow.path
    assert subflow_path is not None
    ledger = json.loads(subflow_path.read_text())
    ledger["steps"].append({"name": "save data", "state": "Incomplete"})
    subflow_path.write_text(json.dumps(ledger))
    monkeypatch.setattr(runner, "get_eda_instance", lambda **_: native_module)
    analyze = Mock()
    monkeypatch.setattr(runner, "run_analysis", analyze)

    def write_model(**kwargs):
        for key in ("output_lib_path", "output_min_lib_path"):
            path = kwargs[key]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("library(gcd) {}")

    native_module.write_timing_model.side_effect = write_model

    capture = workspace.directory / "capture"
    if record:
        capture.mkdir()
        monkeypatch.setenv("ECC_REPLAY_SHARED_GEOMETRY", "1")
        monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(capture))
        monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    else:
        monkeypatch.delenv("ECC_REPLAY_CAPTURE_DIR", raising=False)
    native_module.ecc = Mock()
    native_module.ecc.replay_geometry.return_value = "{}"
    manifest = step.output.geometry_manifest
    assert manifest is not None
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("previous attempt")

    def write_geometry(**kwargs):
        if snapshot == "exception":
            raise RuntimeError("test snapshot error")
        if snapshot == "saved":
            manifest.write_text("new snapshot")
        return snapshot != "failed"

    warning = Mock()
    monkeypatch.setattr(workspace.logger, "warning", warning)
    native_module.geometry_snapshot_save.side_effect = write_geometry
    assert runner.run_harden(workspace, step)
    analyze.assert_called_once()
    native_module.geometry_snapshot_save.assert_called_once_with(
        output_dir=step.output.geometry, thumbnail_path=step.output.image
    )
    assert manifest.is_file() == (snapshot == "saved")
    assert warning.called == (snapshot != "saved")
    native_module.write_abstract_lef.assert_called_once()
    native_module.gds_save.assert_called_once()
    final_sample = capture / "native-final.json"
    assert final_sample.is_file() == record
    if record:
        frame = json.loads(final_sample.read_text())
        assert frame["subflow"] == "run harden"
        if snapshot == "saved":
            native_module.ecc.replay_geometry.assert_not_called()
            assert frame["scope"] == "shared_geometry"
        else:
            baseline = json.loads((capture / "native-input.json").read_text(encoding="utf-8"))
            assert baseline["state_domain"] == "native_input"
            assert "scope" not in baseline and "scope" not in frame
            assert baseline["objects"] == frame["objects"] == {}
    stages = json.loads(subflow_path.read_text())["steps"]
    assert [(stage["name"], stage["state"]) for stage in stages] == [
        ("load data", "Success"),
        ("run harden", "Success"),
    ]

    typical = next(item for item in config["liberty"] if item["corner"] == "TYP")
    timing_model = native_module.write_timing_model.call_args.kwargs
    assert timing_model["lib_paths"] == typical["path"]
    assert timing_model["spef_path"] == str(
        workspace.directory / "rcx_ecc" / "output" / "gcd_TYPICAL_25C.spef"
    )
    assert timing_model["sdc_path"] == (
        workspace.directory / "origin" / "post_CTS" / "TYP_25_TYPICAL.tcl"
    )


@pytest.mark.parametrize("custom", [False, True])
def test_cts_receives_pre_cts_constraints(timing_workspace, native_module, monkeypatch, custom):
    workspace = timing_workspace
    filename = "TYP_25_TYPICAL.tcl"
    if custom:
        from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE

        source = workspace.directory / "user.tcl"
        source.write_text(SDC_INPUT_TEMPLATE)
        workspace.parameters.data.update(SdcInputs.from_file(source).parameters())
    step = build_step(workspace, StepEnum.CTS.value, input_def=None, input_verilog=None)
    build_step_space(step)
    native_module.run_cts.return_value = False
    monkeypatch.setattr(runner, "EccSubFlow", Mock())
    assert runner.run_cts(workspace, step, native_module) is False
    native_module.update_sta_data_config.assert_called_once_with(
        db_config="",
        output_dir=step.data.dir,
        lib_paths=workspace.pdk.libs,
        sdc_path=workspace.directory / "origin/pre_CTS" / filename,
    )


def test_post_synthesis_sta_receives_pre_cts_typical(timing_workspace, native_module):
    workspace = timing_workspace
    step = build_step(workspace, StepEnum.SYNTHESIS.value, input_def=None, input_verilog=None)
    build_step_space(step)
    assert step.output.verilog is not None
    step.output.verilog.write_text("module gcd; endmodule\n")
    assert runner.run_sta_without_spef(workspace, step, native_module) is True
    assert (
        native_module.run_timing.call_args.kwargs["sdc_path"]
        == workspace.directory / "origin/pre_CTS/TYP_25_TYPICAL.tcl"
    )


@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize(
    ("dreamplace_overrides", "phase"),
    [
        ({}, "pre_CTS"),
        ({"diff_sizing_timing_rc_mode": "gr"}, "pre_CTS"),
        ({"diff_sizing_timing_rc_mode": "placement"}, "pre_CTS"),
        ({"diff_sizing_timing_rc_mode": "spef"}, "post_CTS"),
    ],
)
def test_diff_sizing_selects_post_cts_constraints_only_in_spef_mode(
    timing_workspace, custom, dreamplace_overrides, phase
):
    workspace = timing_workspace
    filename = "TYP_25_TYPICAL.tcl"
    if custom:
        workspace.pdk.sdc = workspace.directory / "user.sdc"
        workspace.pdk.sdc.write_text("create_clock -period 10 [get_ports clk]\n")
        generate_timing_scripts(workspace)
        filename = "user.sdc.ecc.tcl"
    workspace.parameters.data["config_overrides"] = {"dreamplace": dreamplace_overrides}
    step = build_step(workspace, StepEnum.DIFF_SIZING.value, input_def=None, input_verilog=None)
    assert step_tcl_path(workspace, step) == workspace.directory / "origin" / phase / filename


@pytest.mark.parametrize(
    ("source_states", "phase"),
    [
        # CTS ran upstream: the clock tree travels with the design.
        (frozenset({DesignState.PLACED, DesignState.CLOCK_TREE, DesignState.LEGAL}), "post_CTS"),
        # The flow skipped CTS: routing keeps the ideal-clock constraints.
        (frozenset({DesignState.PLACED, DesignState.LEGAL}), "pre_CTS"),
    ],
)
def test_constraint_phase_follows_the_clock_tree_of_the_input_design(
    timing_workspace, source_states, phase
):
    workspace = timing_workspace
    source = UpstreamResponse("11_legalization_dreamplace", "attempt-legal")
    write_response(
        workspace.directory / source.step_directory,
        StepResponse(
            step=StepEnum.LEGALIZATION.value,
            tool="dreamplace",
            attempt_id="attempt-legal",
            status=ResponseStatus.SUCCESS,
            design=DesignFiles(),
            design_states=source_states,
            outputs={},
            design_source=None,
            upstream={},
            warnings=frozenset(),
        ),
    )
    step = build_step(workspace, StepEnum.ROUTING.value, input_def=None, input_verilog=None)
    assert step.directory is not None
    write_request(
        StepRequest(
            workspace_directory=workspace.directory,
            step=StepEnum.ROUTING.value,
            tool="ecc",
            step_directory=step.directory.name,
            attempt_id="attempt-route",
            inputs=StepInputs(),
            design_source=source,
            upstream={},
            final_step=False,
            layout_image=False,
        )
    )

    assert step_tcl_path(workspace, step) == (
        workspace.directory / "origin" / phase / "TYP_25_TYPICAL.tcl"
    )
