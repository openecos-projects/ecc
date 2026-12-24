"""Chip floorplan defaults follow IO mode without changing user-owned settings."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from chipcompiler.data import StepEnum, create_workspace, save_parameter
from chipcompiler.data.config_params.floorplan import (
    FLOORPLAN_MODE_PARAMS,
    floorplan_mode_defaults,
    pdn_defaults,
)
from chipcompiler.data.parameter import get_design_parameters
from chipcompiler.data.parameter_schema import build_config_overrides, resolve_parameters
from chipcompiler.data.pdk import PDK, get_pdk
from chipcompiler.data.workspace import _load_default_floorplan_config, refresh_workspace_config
from chipcompiler.data.workspace.floorplan_pdn import refresh_pdn_defaults
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.params import (
    lookup_schema,
    unset_workspace_param,
    update_workspace_param_value,
    workspace_param_value,
)
from chipcompiler.utility import json_read

_CONFIGS_DIR = Path(__file__).resolve().parents[2] / "chipcompiler" / "tools" / "ecc" / "configs"


def _margin_dict(pair: object) -> dict[str, float]:
    assert isinstance(pair, list) and len(pair) >= 2
    horizontal, vertical = float(pair[0]), float(pair[1])
    return {
        "left_micron": horizontal,
        "right_micron": horizontal,
        "top_micron": vertical,
        "bottom_micron": vertical,
    }


def _expected_floorplan(pdk: PDK, mode: str) -> dict:
    expected = tool_config(
        _CONFIGS_DIR,
        "floorplan_ecc.json",
        pdk,
        mode="io_cell" if mode == "io_cell" else "",
    )
    expected["die_builder"]["margin"] = _margin_dict(
        floorplan_mode_defaults(pdk, mode)["floorplan.core_margin"]
    )
    return expected


@pytest.fixture
def pdk():
    return PDK(name="ics55", version="v2")


@pytest.fixture
def floorplan(pdk):
    return _load_default_floorplan_config(pdk)


@pytest.mark.parametrize("pdk_name", ["ics55", "ics55-v1", "sg13g2", "custom", None])
@pytest.mark.parametrize("mode", ["auto", "file", "io_cell"])
def test_resolved_defaults_match_workspace_floorplan(pdk_name, mode):
    if pdk_name == "ics55":
        pdk = PDK(name="ics55", version="v2")
    elif pdk_name == "ics55-v1":
        pdk = PDK(name="ics55", version="v1")
    else:
        pdk = get_pdk(pdk_name or "", validate=False)
    floorplan = _load_default_floorplan_config(pdk)
    resolved, errors = resolve_parameters(
        toml_overrides={"floorplan.io_placer.mode": mode}, pdk=pdk
    )
    assert not errors
    patch = build_config_overrides(resolved)
    expected = _expected_floorplan(pdk, mode)

    refresh_pdn_defaults(
        floorplan,
        {"pdk": pdk.name, "config_overrides": patch},
        pdk,
    )

    assert floorplan == expected
    mode_defaults = floorplan_mode_defaults(pdk, mode)
    assert {
        item.param: {"value": item.value, "default": item.default, "source": item.source}
        for item in resolved
        if item.param in FLOORPLAN_MODE_PARAMS
    } == {
        param: {"value": value, "default": value, "source": "default"}
        for param, value in mode_defaults.items()
    }


@pytest.mark.parametrize("mode", ["auto", "file"])
def test_mode_switch_restores_core_defaults_and_stages_definition(tmp_path, floorplan, pdk, mode):
    baseline = deepcopy(floorplan)
    core_section = {"margin": [2, 2], "utilitization": 0.4, "aspect_ratio": 1}
    parameters = {
        "pdk": "ics55",
        "core": core_section,
        "config_overrides": {"floorplan": {"io_placer": {"mode": "io_cell"}}},
    }
    refresh_pdn_defaults(floorplan, parameters, pdk, config_dir=tmp_path)
    chip = _expected_floorplan(pdk, "io_cell")
    assert floorplan == chip
    assert core_section["margin"] == [2, 2]
    assert [stripe["routing_layer_name"] for stripe in floorplan["pdn_generator"]["stripe"]] == [
        "MET4",
        "MET5",
        "T4M2",
        "RDL",
    ]
    staged_def = tmp_path / "io_cell_definition.json"
    shipped_def = _CONFIGS_DIR / "pdk" / "ics55-v2" / "io_cell" / "io_cell_definition.json"
    assert staged_def.read_bytes() == shipped_def.read_bytes()

    refresh_pdn_defaults(floorplan, parameters, pdk, config_dir=tmp_path)
    assert floorplan == chip

    parameters["config_overrides"]["floorplan"]["io_placer"]["mode"] = mode
    refresh_pdn_defaults(floorplan, parameters, pdk, config_dir=tmp_path)
    assert floorplan == baseline
    assert not staged_def.exists()
    refresh_pdn_defaults(floorplan, parameters, pdk, config_dir=tmp_path)
    assert floorplan == baseline


@pytest.mark.parametrize("name", ["stripe", "connect_layers"])
@pytest.mark.parametrize("custom", [False, True], ids=["explicit-core-default", "custom-list"])
def test_explicit_lists_replace_defaults_independently(floorplan, pdk, name, custom):
    value = [] if custom else deepcopy(floorplan["pdn_generator"][name])
    resolved, errors = resolve_parameters(
        toml_overrides={
            "floorplan.io_placer.mode": "io_cell",
            f"floorplan.pdn_generator.{name}": value,
        },
        pdk=pdk,
    )
    assert not errors
    patch = build_config_overrides(resolved)
    expected = _expected_floorplan(pdk, "io_cell")
    expected["pdn_generator"][name] = value

    refresh_pdn_defaults(floorplan, {"pdk": "ics55", "config_overrides": patch}, pdk)
    floorplan["pdn_generator"].update(patch["floorplan"]["pdn_generator"])
    assert floorplan == expected


def test_explicit_core_margin_is_preserved_in_io_cell_mode(floorplan, pdk):
    core_section = {"margin": [2, 2], "utilitization": 0.4, "aspect_ratio": 1}
    parameters = {
        "pdk": "ics55",
        "core": core_section,
        "_param_sources": {"floorplan.core_margin": "ecc.toml"},
        "config_overrides": {"floorplan": {"io_placer": {"mode": "io_cell"}}},
    }
    expected = _expected_floorplan(pdk, "io_cell")
    expected["die_builder"]["margin"] = _margin_dict([2, 2])

    refresh_pdn_defaults(floorplan, parameters, pdk)

    assert core_section["margin"] == [2, 2]
    assert floorplan == expected


def test_workspace_unset_mode_params_restores_active_mode_defaults(
    tmp_path, minimal_ics55_pdk_factory
):
    rtl = tmp_path / "gcd.v"
    rtl.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    workspace = create_workspace(
        directory=str(tmp_path / "workspace"),
        origin_def="",
        origin_verilog=str(rtl),
        pdk="ics55",
        parameters=get_design_parameters("ics55", "gcd").data,
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
    )
    assert workspace is not None

    mode_schema = lookup_schema("floorplan.io_placer.mode")
    connect_schema = lookup_schema("floorplan.pdn_generator.io_core_connect")
    margin_schema = lookup_schema("floorplan.core_margin")
    assert mode_schema is not None and connect_schema is not None and margin_schema is not None

    update_workspace_param_value(workspace, mode_schema, "io_cell")
    assert save_parameter(workspace.parameters)
    refresh_workspace_config(workspace)
    assert workspace_param_value(workspace, margin_schema) == [140, 140]
    assert workspace.parameters.data["core"]["margin"] == [2, 2]
    assert (workspace.config["dir"] / "io_cell_definition.json").is_file()

    custom_connect = {"enable": True, "min_contacts_per_port": 3}
    update_workspace_param_value(workspace, connect_schema, custom_connect)
    update_workspace_param_value(workspace, margin_schema, [30, 30])
    assert save_parameter(workspace.parameters)
    refresh_workspace_config(workspace)
    assert (
        json_read(workspace.config[StepEnum.FLOORPLAN.value])["pdn_generator"]["io_core_connect"]
        == custom_connect
    )

    update_workspace_param_value(workspace, mode_schema, "auto")
    assert unset_workspace_param(workspace, connect_schema) == ({"enable": False}, "pre_floorplan")
    assert unset_workspace_param(workspace, margin_schema) == ([2, 2], "pre_floorplan")
    assert save_parameter(workspace.parameters)
    refresh_workspace_config(workspace)

    refreshed = json_read(workspace.config[StepEnum.FLOORPLAN.value])
    assert refreshed["pdn_generator"]["io_core_connect"] == {"enable": False}
    assert refreshed["die_builder"]["margin"] == _margin_dict([2, 2])
    assert workspace_param_value(workspace, margin_schema) == [2, 2]
    assert not (workspace.config["dir"] / "io_cell_definition.json").exists()


def test_pdk_carried_margin_override_wins_for_sg13g2(tmp_path):
    sg13g2 = get_pdk("sg13g2", validate=False)
    sg13g2.root = tmp_path
    override = tmp_path / "ecc-configs" / "ecc" / "floorplan_ecc.json"
    override.parent.mkdir(parents=True)
    override.write_text(json.dumps({"die_builder": {"margin": _margin_dict([2, 2])}}))

    assert floorplan_mode_defaults(sg13g2, "auto")["floorplan.core_margin"] == [2, 2]


def test_imported_custom_mesh_and_margin_are_not_overwritten(floorplan, pdk):
    floorplan["io_placer"]["mode"] = "io_cell"
    floorplan["pdn_generator"].update({"stripe": [], "connect_layers": []})
    custom_margin = _margin_dict([25, 25])
    floorplan["die_builder"]["margin"] = deepcopy(custom_margin)
    expected = _expected_floorplan(pdk, "io_cell")
    expected["io_placer"]["mode"] = "io_cell"
    expected["pdn_generator"].update({"stripe": [], "connect_layers": []})
    expected["die_builder"]["margin"] = custom_margin

    refresh_pdn_defaults(floorplan, {}, pdk)

    assert floorplan == expected


def test_cli_mode_takes_precedence_over_project_mode(floorplan, pdk):
    resolved, errors = resolve_parameters(
        manifest_overrides={"floorplan.io_placer.mode": "io_cell"},
        toml_overrides={"floorplan.io_placer.mode": "file"},
        cli_overrides={"floorplan.io_placer.mode": "io_cell"},
        pdk=pdk,
    )
    assert not errors
    patch = build_config_overrides(resolved)
    refresh_pdn_defaults(floorplan, {"config_overrides": patch}, pdk)
    assert {
        name: floorplan["pdn_generator"][name] for name in ("stripe", "connect_layers")
    } == pdn_defaults(pdk, "io_cell")


@pytest.mark.parametrize("name", ["stripe", "connect_layers"])
def test_pdk_carried_mesh_wins_over_shipped_chip_defaults(tmp_path, pdk, name):
    pdk.root = tmp_path
    override = tmp_path / "ecc-configs" / "ecc" / "floorplan_ecc.json"
    override.parent.mkdir(parents=True)
    # Even an explicit list equal to the shipped core baseline is user-owned.
    custom = pdn_defaults(pdk, "auto")[name]
    override.write_text(json.dumps({"pdn_generator": {name: custom}}))
    floorplan = _load_default_floorplan_config(pdk)
    expected = _expected_floorplan(pdk, "io_cell")

    refresh_pdn_defaults(
        floorplan, {"config_overrides": {"floorplan": {"io_placer": {"mode": "io_cell"}}}}, pdk
    )

    assert floorplan == expected


def test_pdk_carried_io_cell_mesh_overrides_both_common_and_shipped_defaults(tmp_path, pdk):
    pdk.root = tmp_path
    common = tmp_path / "ecc-configs" / "ecc" / "floorplan_ecc.json"
    mode = common.parent / "io_cell" / common.name
    mode.parent.mkdir(parents=True)
    common.write_text(json.dumps({"pdn_generator": {"stripe": [], "connect_layers": []}}))
    custom = {"stripe": [{"routing_layer_name": "TOP"}], "connect_layers": []}
    mode.write_text(json.dumps({"pdn_generator": custom}))

    assert pdn_defaults(pdk, "io_cell") == custom
    assert pdn_defaults(pdk, "auto") == {"stripe": [], "connect_layers": []}


def test_pdk_carried_io_cell_definition_wins_over_shipped_file(tmp_path, floorplan, pdk):
    pdk.root = tmp_path / "pdk"
    custom_def = pdk.root / "ecc-configs" / "ecc" / "io_cell" / "io_cell_definition.json"
    custom_def.parent.mkdir(parents=True)
    custom_def.write_text('{"corner": {"master": "CUSTOM_CORNER"}}\n')
    config_dir = tmp_path / "config"
    config_dir.mkdir()

    refresh_pdn_defaults(
        floorplan,
        {"config_overrides": {"floorplan": {"io_placer": {"mode": "io_cell"}}}},
        pdk,
        config_dir=config_dir,
    )

    assert (config_dir / "io_cell_definition.json").read_bytes() == custom_def.read_bytes()


def test_ics55_v2_io_cell_enables_io_pads_source_mode_and_pad_anchors():
    pdk_v2 = PDK(name="ics55", version="v2")
    assert floorplan_mode_defaults(pdk_v2, "auto")["floorplan.pdn_generator.source_mode"] == "mesh"
    assert (
        floorplan_mode_defaults(pdk_v2, "io_cell")["floorplan.pdn_generator.source_mode"]
        == "io_pads"
    )
    shipped_def = json_read(
        _CONFIGS_DIR / "pdk" / "ics55-v2" / "io_cell" / "io_cell_definition.json"
    )
    members = {m["master"]: m for m in shipped_def["power_groups"][0]["members"]}
    for master in ("PVDD1", "PVSS1", "PVSS2", "PVDD2"):
        assert members[master]["source"] == {"layer": "MET4", "anchor_um": [15.0, 70.508]}
    assert shipped_def["pad_sources"] == [
        {
            "master": "PVDDANA1I",
            "pin": "AVDDI",
            "source": {"layer": "MET4", "anchor_um": [15.0, 70.508]},
        },
        {
            "master": "PVSSANA1I",
            "pin": "AVSSI",
            "source": {"layer": "MET4", "anchor_um": [15.0, 70.508]},
        },
    ]
    assert all("source" not in rc for rc in shipped_def["ring_cells"])


@pytest.mark.parametrize(
    "strip_sources",
    [True, False],
    ids=["pre-source", "pre-pad-sources"],
)
def test_pristine_legacy_ics55_v2_io_cell_definition_upgrades_while_user_edits_survive(
    tmp_path, floorplan, pdk, strip_sources
):
    shipped_path = _CONFIGS_DIR / "pdk" / "ics55-v2" / "io_cell" / "io_cell_definition.json"
    legacy_data = deepcopy(json_read(shipped_path))
    if strip_sources:
        for member in legacy_data["power_groups"][0]["members"]:
            member.pop("source", None)
    legacy_data.pop("pad_sources", None)

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    staged = config_dir / "io_cell_definition.json"
    staged.write_text(json.dumps(legacy_data, indent=2) + "\n", encoding="utf-8")

    refresh_pdn_defaults(
        floorplan,
        {"config_overrides": {"floorplan": {"io_placer": {"mode": "io_cell"}}}},
        pdk,
        config_dir=config_dir,
    )
    assert staged.read_bytes() == shipped_path.read_bytes()

    custom = b'{"corner": {"master": "USER_CORNER"}}\n'
    staged.write_bytes(custom)
    refresh_pdn_defaults(
        floorplan,
        {"config_overrides": {"floorplan": {"io_placer": {"mode": "io_cell"}}}},
        pdk,
        config_dir=config_dir,
    )
    assert staged.read_bytes() == custom


@pytest.mark.parametrize(
    "updates",
    [
        [
            ("floorplan.io_placer.mode", "io_cell"),
            ("floorplan.pdn_generator.source_mode", "mesh"),
        ],
        [
            ("floorplan.pdn_generator.source_mode", "mesh"),
            ("floorplan.io_placer.mode", "io_cell"),
        ],
    ],
)
def test_batch_mode_switch_preserves_explicit_source_mode_and_public_default(
    tmp_path, minimal_ics55_pdk_factory, updates
):
    from chipcompiler.engine.workspace.configuration import (
        _public_parameter_record,
        _should_apply_parameter,
    )

    rtl = tmp_path / "gcd.v"
    rtl.write_text("module gcd(input clk, output y); assign y = clk; endmodule\n")
    workspace = create_workspace(
        directory=str(tmp_path / "workspace"),
        origin_def="",
        origin_verilog=str(rtl),
        pdk="ics55",
        parameters=get_design_parameters("ics55", "gcd").data,
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
    )
    assert workspace is not None

    mode_changing = any(key == "floorplan.io_placer.mode" for key, _ in updates)
    for key, value in updates:
        schema = lookup_schema(key)
        assert schema is not None
        if _should_apply_parameter(workspace, schema, value, mode_changing=mode_changing):
            update_workspace_param_value(workspace, schema, value)
    assert save_parameter(workspace.parameters)
    refresh_workspace_config(workspace)

    refreshed = json_read(workspace.config[StepEnum.FLOORPLAN.value])
    assert refreshed["io_placer"]["mode"] == "io_cell"
    assert refreshed["pdn_generator"]["source_mode"] == "mesh"

    source_schema = lookup_schema("floorplan.pdn_generator.source_mode")
    assert source_schema is not None
    record = _public_parameter_record(workspace, source_schema, StepEnum.PRE_FLOORPLAN.value)
    assert record["value"] == "mesh"
    assert record["default"] == "io_pads"
