from copy import deepcopy

import pytest

import chipcompiler.data.workspace as workspace_data
from chipcompiler.data import (
    StepEnum,
    create_workspace,
    get_design_parameters,
    load_workspace,
)
from chipcompiler.data.workspace import (
    Workspace,
    init_workspace_config,
    refresh_workspace_config,
    update_step_config,
)
from chipcompiler.data.workspace.layout import EccData, EccOutput, EccStep, StepInput
from chipcompiler.utility import json_read, json_write
from test.data._workspace_helpers import (
    _create_loaded_ics55_workspace,
    _read_parameters,
    _write_parameters,
)


def test_workspace_config_refresh_uses_updated_parameters(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=str(pdk_root),
    )

    workspace = load_workspace(str(workspace_dir))
    assert workspace is not None
    init_workspace_config(workspace)

    filler = json_read(workspace.config["filler"])
    # Refresh validates the filler config without stripping the PDK's MJ selection.
    assert filler == {"-min_filler_width": 1, "MJ": {"-filler": ""}}


def test_refresh_workspace_config_updates_all_parameter_derived_fields(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace_dir = tmp_path / "workspace"
    create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters=default_ics55_parameters,
        pdk_root=str(pdk_root),
    )

    workspace = load_workspace(str(workspace_dir))
    assert workspace is not None
    from chipcompiler.data import save_parameter
    from chipcompiler.params import lookup_schema, update_workspace_param_value
    from test.flow_fixture import current_flow_document

    workspace.flow.data = current_flow_document(
        [{"name": "placement", "tool": "dreamplace", "state": "Unstart"}]
    )
    expected_io_placer = json_read(workspace.config[StepEnum.FLOORPLAN.value])["io_placer"]
    edits = {
        "cts.max_fanout": 91,
        "route.bottom_layer": "MET3",
        "route.top_layer": "MET6",
    }
    placement_edits = {
        "place.target_density": 0.42,
        "place.stop_overflow": 0.07,
        "place.cell_padding_sites": 3,
        "place.routability_opt_flag": 0,
    }
    for param, value in edits.items():
        schema = lookup_schema(param)
        assert schema is not None
        update_workspace_param_value(workspace, schema, value)
    for param, value in placement_edits.items():
        schema = lookup_schema(param)
        assert schema is not None
        update_workspace_param_value(workspace, schema, value, step="placement")
    assert save_parameter(workspace.parameters)

    cts = json_read(workspace.config[StepEnum.CTS.value])
    cts["skew_bound"] = "0.13"
    json_write(workspace.config[StepEnum.CTS.value], cts)

    refresh_workspace_config(workspace)

    filler = json_read(workspace.config["filler"])
    db = json_read(workspace.config["db"])
    floorplan = json_read(workspace.config[StepEnum.FLOORPLAN.value])
    routing = json_read(workspace.config["routing"])
    cts = json_read(workspace.config[StepEnum.CTS.value])

    assert cts["max_fanout"] == 91
    assert cts["buffer_type"] == workspace.pdk.buffers
    assert cts["skew_bound"] == "0.13"
    # Refresh validates the filler config without stripping the PDK's MJ selection.
    assert filler == {"-min_filler_width": 1, "MJ": {"-filler": ""}}
    assert db["LayerSettings"]["routing_layer_1st"] == "MET3"
    assert routing["RT"]["-bottom_routing_layer"] == "MET3"
    assert routing["RT"]["-top_routing_layer"] == "MET6"
    # DreamPlace values are step-scoped: the refresh keeps them for the step to replay.
    assert workspace.parameters.data["step_params"] == {"placement": placement_edits}
    assert floorplan["die_builder"] == {
        "mode": "die_util",
        "site_name": "SC9T_site",
        "margin": {
            "left_micron": 2,
            "right_micron": 2,
            "top_micron": 2,
            "bottom_micron": 2,
        },
        "die_util": {"aspect_ratio": 1, "utilization": 0.4},
        "die_size": {"width_micron": 100.1, "height_micron": 246.6},
    }
    assert floorplan["macro_placer"] == {
        "file_path": "",
        "macro_placement_halo": 3.0,
        "macro_routing_halo": 3.0,
    }
    assert floorplan["io_placer"] == expected_io_placer


def test_refresh_workspace_config_restores_missing_floorplan_fields(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    _, workspace = _create_loaded_ics55_workspace(
        tmp_path,
        "workspace_legacy_floorplan",
        minimal_ics55_pdk_factory,
        default_ics55_parameters,
    )
    config_path = workspace.config[StepEnum.FLOORPLAN.value]
    floorplan = json_read(config_path)
    expected_macro_placer = floorplan["macro_placer"].copy()
    expected_io_placer = floorplan["io_placer"].copy()
    floorplan["macro_placer"].pop("file_path")
    floorplan["io_placer"].pop("mode")
    floorplan["io_placer"].pop("file_path")
    json_write(config_path, floorplan)

    refresh_workspace_config(workspace)

    refreshed = json_read(config_path)
    assert refreshed["macro_placer"] == expected_macro_placer
    assert refreshed["io_placer"] == expected_io_placer


def test_refresh_workspace_config_updates_generated_sdc_frequency(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    workspace_dir, workspace = _create_loaded_ics55_workspace(
        tmp_path,
        "workspace_generated_sdc",
        minimal_ics55_pdk_factory,
        default_ics55_parameters,
    )
    parameter_path = workspace_dir / "home" / "params.toml"
    params = _read_parameters(parameter_path)
    params["frequency_max"] = 250.0
    _write_parameters(parameter_path, params)

    refresh_workspace_config(workspace)

    assert "set clk_freq_mhz 250.0" in workspace.pdk.sdc.read_text(encoding="utf-8")


def test_refresh_workspace_config_preserves_nested_dreamplace_override_precedence(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    workspace_dir, workspace = _create_loaded_ics55_workspace(
        tmp_path,
        "workspace_dreamplace_precedence",
        minimal_ics55_pdk_factory,
        default_ics55_parameters,
    )
    parameter_path = workspace_dir / "home" / "params.toml"
    params = _read_parameters(parameter_path)
    params["target_density"] = 0.25
    params["routability_opt_flag"] = "true"
    params["dreamplace"] = {
        "target_density": 0.88,
        "routability_opt_flag": 0,
    }
    _write_parameters(parameter_path, params)

    refresh_workspace_config(workspace)

    dreamplace = json_read(workspace.config["dreamplace"])
    assert dreamplace["target_density"] == 0.88
    assert dreamplace["routability_opt_flag"] == 0


def test_apply_config_overrides_validates_every_target_before_writing(tmp_path):
    from chipcompiler.data.workspace.config_overrides import apply_config_overrides

    cts_path = tmp_path / "cts.json"
    json_write(cts_path, {"skew_bound": "0.05"})
    parameters = {
        "config_overrides": {
            "cts.json": {"skew_bound": "0.20"},
            "bogus.json": {"threads": 1},
        }
    }

    with pytest.raises(ValueError, match="unknown config override target"):
        apply_config_overrides({"cts.json": cts_path}, parameters)

    # The valid first override is not persisted when a later target is invalid.
    assert json_read(cts_path) == {"skew_bound": "0.05"}


def test_refresh_workspace_config_reapplies_direct_config_overrides(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters={
            **default_ics55_parameters,
            "config_overrides": {
                "cts": {"skew_bound": "0.05"},
                "dreamplace": {"num_threads": 12},
            },
        },
        pdk_root=str(pdk_root),
    )
    assert workspace is not None

    cts = json_read(workspace.config[StepEnum.CTS.value])
    dreamplace = json_read(workspace.config["dreamplace"])
    assert cts["skew_bound"] == "0.05"
    assert cts["buffer_type"] == workspace.pdk.buffers
    assert dreamplace["num_threads"] == 12

    cts["skew_bound"] = "0.20"
    dreamplace["num_threads"] = 1
    json_write(workspace.config[StepEnum.CTS.value], cts)
    json_write(workspace.config["dreamplace"], dreamplace)

    refresh_workspace_config(workspace)

    cts = json_read(workspace.config[StepEnum.CTS.value])
    assert cts["skew_bound"] == "0.05"
    assert cts["buffer_type"] == workspace.pdk.buffers
    assert json_read(workspace.config["dreamplace"])["num_threads"] == 12


def test_refresh_workspace_config_expands_pdk_relative_sta_liberty_overrides(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    relative_liberty = [
        {
            "corner": "MAX",
            "temperature": 125,
            "path": [
                "/IP/STD_cell/ICsprout55_SC9T_BASIC_SVT/liberty/ICsprout55_9TSVT_ss_v1p08_125c_basic_nldm.lib"
            ],
        }
    ]
    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters={
            **default_ics55_parameters,
            "config_overrides": {"sta": {"liberty": deepcopy(relative_liberty)}},
        },
        pdk_root=str(pdk_root),
    )
    assert workspace is not None

    expected = [str(pdk_root / path.lstrip("/")) for path in relative_liberty[0]["path"]]
    sta = json_read(workspace.config[StepEnum.STA.value])
    assert sta["liberty"][0]["path"] == expected

    refresh_workspace_config(workspace)

    sta = json_read(workspace.config[StepEnum.STA.value])
    assert sta["liberty"][0]["path"] == expected


def test_update_step_config_keeps_sta_liberty_expanded_after_override_replay(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    relative_liberty = [
        {
            "corner": "MAX",
            "temperature": 125,
            "path": [
                "/IP/STD_cell/ICsprout55_SC9T_BASIC_SVT/liberty/ICsprout55_9TSVT_ss_v1p08_125c_basic_nldm.lib"
            ],
        }
    ]
    workspace_dir = tmp_path / "workspace"
    workspace = create_workspace(
        directory=str(workspace_dir),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters={
            **default_ics55_parameters,
            "config_overrides": {"sta": {"liberty": deepcopy(relative_liberty)}},
        },
        pdk_root=str(pdk_root),
    )
    assert workspace is not None
    expected = [str(pdk_root / path.lstrip("/")) for path in relative_liberty[0]["path"]]

    step = EccStep(
        name=StepEnum.POST_FLOORPLAN.value,
        input=StepInput(),
        output=EccOutput(dir=workspace_dir / "post_floorplan_ecc" / "output"),
        data=EccData(
            steps={StepEnum.POST_FLOORPLAN.value: workspace_dir / "post_floorplan_ecc" / "data"}
        ),
    )

    update_step_config(workspace, step)

    sta = json_read(workspace.config[StepEnum.STA.value])
    assert sta["liberty"][0]["path"] == expected


def test_refresh_sta_config_does_not_overwrite_corrupt_json(tmp_path):
    sta_path = tmp_path / "sta_ecc.json"
    workspace = Workspace(directory=tmp_path, config={StepEnum.STA.value: sta_path})
    workspace.pdk.root = tmp_path / "pdk"
    sta_path.write_text("{corrupt", encoding="utf-8")

    with pytest.raises(Exception):  # noqa: B017 - exact parser error is implementation-specific
        workspace_data._refresh_sta_config(workspace)
    assert sta_path.read_text(encoding="utf-8") == "{corrupt"


def test_update_step_config_preserves_floorplan_mode_override_after_result_backfill(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    workspace_dir, workspace = _create_loaded_ics55_workspace(
        tmp_path,
        "workspace_floorplan_mode_override",
        minimal_ics55_pdk_factory,
        default_ics55_parameters,
    )
    parameters = _read_parameters(workspace_dir / "home" / "params.toml")
    parameters["die"] = {"size": [31.8, 32.0], "area": 1017.6}
    parameters["config_overrides"] = {
        "floorplan": {"die_builder": {"mode": "die_util"}},
    }
    _write_parameters(workspace_dir / "home" / "params.toml", parameters)
    workspace.parameters.data = parameters

    step = EccStep(
        name=StepEnum.POST_FLOORPLAN.value,
        input=StepInput(),
        output=EccOutput(dir=workspace_dir / "post_floorplan_ecc" / "output"),
        data=EccData(
            steps={StepEnum.POST_FLOORPLAN.value: workspace_dir / "post_floorplan_ecc" / "data"}
        ),
    )

    update_step_config(workspace, step)

    floorplan = json_read(workspace.config[StepEnum.FLOORPLAN.value])
    assert floorplan["die_builder"]["mode"] == "die_util"


@pytest.mark.parametrize("as_parameters_object", [False, True])
def test_create_workspace_v2_applies_one_bottom_layer_to_every_routing_target(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters, as_parameters_object
):
    """ICS55 routes signals from MET2 up and every target agrees.

    MET1 holds the cell pins, the cells' internal metal and the row power rails,
    so routing it shorts signals into the rails and cell interiors.

    The layer must not be promoted into parameters: parameters outrank the
    tool-config layers, so a copy there would override a PDK supplying its own.
    """
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    parameters = (
        get_design_parameters("ics55", "gcd")
        if as_parameters_object
        else deepcopy(default_ics55_parameters)
    )
    workspace = create_workspace(
        directory=tmp_path / "workspace",
        origin_def="",
        origin_verilog=rtl_path,
        pdk="ics55",
        parameters=parameters,
        pdk_root=pdk_root,
    )
    assert workspace is not None
    assert workspace.pdk.config_variant == "ics55-v2"
    assert "bottom_layer" not in workspace.parameters.data

    routing = json_read(workspace.config["routing"])
    db = json_read(workspace.config["db"])
    dreamplace = json_read(workspace.config["dreamplace"])
    assert (
        routing["RT"]["-bottom_routing_layer"],
        db["LayerSettings"]["routing_layer_1st"],
        dreamplace["gpugr_bottom_routing_layer"],
    ) == ("MET2", "MET2", "MET2")


def test_create_workspace_v2_explicit_layer_overrides_the_pdk_configuration(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    """Parameter fan-out is reserved for what the caller asked for explicitly."""
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace = create_workspace(
        directory=tmp_path / "workspace",
        origin_def="",
        origin_verilog=rtl_path,
        pdk="ics55",
        parameters={**deepcopy(default_ics55_parameters), "bottom_layer": "MET3"},
        pdk_root=pdk_root,
    )
    assert workspace is not None
    assert workspace.parameters.data["bottom_layer"] == "MET3"
    assert json_read(workspace.config["routing"])["RT"]["-bottom_routing_layer"] == "MET3"
    assert json_read(workspace.config["db"])["LayerSettings"]["routing_layer_1st"] == "MET3"
    assert json_read(workspace.config["dreamplace"])["gpugr_bottom_routing_layer"] == "MET3"


def test_create_workspace_keeps_a_routing_override_carried_by_the_pdk_root(
    tmp_path, minimal_ics55_pdk_factory, default_ics55_parameters
):
    """A PDK's own `ecc-configs/` override survives workspace creation."""
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    override = pdk_root / "ecc-configs" / "ecc" / "routing_ecc.json"
    override.parent.mkdir(parents=True)
    assert json_write(override, {"RT": {"-bottom_routing_layer": "MET3"}})
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    workspace = create_workspace(
        directory=tmp_path / "workspace",
        origin_def="",
        origin_verilog=rtl_path,
        pdk="ics55",
        parameters=deepcopy(default_ics55_parameters),
        pdk_root=pdk_root,
    )
    assert workspace is not None
    assert json_read(workspace.config["routing"])["RT"]["-bottom_routing_layer"] == "MET3"


def test_dreamplace_num_threads_defaults_to_the_thread_budget(
    tmp_path, monkeypatch, minimal_ics55_pdk_factory, default_ics55_parameters
):
    import os

    monkeypatch.delenv("ECC_THREADS", raising=False)
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    parameters = {k: v for k, v in default_ics55_parameters.items() if k != "num_threads"}

    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(64)))
    workspace = create_workspace(
        directory=str(tmp_path / "ws_many_cpus"),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters=parameters,
        pdk_root=str(pdk_root),
    )
    assert workspace is not None
    assert json_read(workspace.config["dreamplace"])["num_threads"] == 8

    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1, 2})
    small_ws = create_workspace(
        directory=str(tmp_path / "ws_few_cpus"),
        origin_def="",
        origin_verilog=str(rtl_path),
        pdk="ics55",
        parameters=parameters,
        pdk_root=str(pdk_root),
    )
    assert small_ws is not None
    assert json_read(small_ws.config["dreamplace"])["num_threads"] == 3

    # Refreshing after an explicit ECC_THREADS=24 run must restore the template cap, not latch 24.
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(64)))
    monkeypatch.setenv("ECC_THREADS", "24")
    refresh_workspace_config(workspace)
    assert json_read(workspace.config["dreamplace"])["num_threads"] == 24
    monkeypatch.delenv("ECC_THREADS")
    refresh_workspace_config(workspace)
    assert json_read(workspace.config["dreamplace"])["num_threads"] == 8


def test_explicit_dreamplace_num_threads_beats_the_thread_budget(
    tmp_path, monkeypatch, minimal_ics55_pdk_factory, default_ics55_parameters
):
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
    rtl_path = tmp_path / "gcd.v"
    rtl_path.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")

    def make(name, extra):
        workspace = create_workspace(
            directory=str(tmp_path / name),
            origin_def="",
            origin_verilog=str(rtl_path),
            pdk="ics55",
            parameters={**default_ics55_parameters, **extra},
            pdk_root=str(pdk_root),
        )
        assert workspace is not None
        return json_read(workspace.config["dreamplace"])["num_threads"]

    monkeypatch.setenv("ECC_THREADS", "7")
    assert make("budget_down", {}) == 7
    monkeypatch.setenv("ECC_THREADS", "12")
    assert make("budget_up", {}) == 12
    assert make("explicit", {"dreamplace": {"num_threads": 3}}) == 3
