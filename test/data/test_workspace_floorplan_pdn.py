"""Chip floorplan defaults follow IO mode without changing user-owned settings."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from chipcompiler.data.config_params.floorplan import (
    FLOORPLAN_MODE_PARAMS,
    floorplan_mode_defaults,
    pdn_defaults,
)
from chipcompiler.data.parameter_schema import build_config_overrides, resolve_parameters
from chipcompiler.data.pdk import PDK, get_pdk
from chipcompiler.data.workspace import _load_default_floorplan_config
from chipcompiler.data.workspace.floorplan_pdn import refresh_pdn_defaults
from chipcompiler.data.workspace.tool_configs import tool_config

_CONFIGS_DIR = Path(__file__).resolve().parents[2] / "chipcompiler" / "tools" / "ecc" / "configs"


def _expected_floorplan(pdk: PDK, mode: str) -> dict:
    return tool_config(
        _CONFIGS_DIR,
        "floorplan_ecc.json",
        pdk,
        mode="io_cell" if mode == "io_cell" else "",
    )


@pytest.fixture(params=["v1", "v2"])
def pdk(request):
    return PDK(name="ics55", version=request.param)


@pytest.fixture
def floorplan(pdk):
    return _load_default_floorplan_config(pdk)


@pytest.mark.parametrize("pdk_name", ["ics55", "sg13g2", "custom", None])
@pytest.mark.parametrize("mode", ["auto", "file", "io_cell"])
def test_resolved_defaults_match_workspace_floorplan(pdk_name, mode):
    pdk = get_pdk(pdk_name or "", validate=False)
    floorplan = _load_default_floorplan_config(pdk)
    resolved, errors = resolve_parameters(
        toml_overrides={"floorplan.io_placer.mode": mode}, pdk=pdk_name
    )
    assert not errors
    patch = build_config_overrides(resolved)
    expected = _expected_floorplan(pdk, mode)
    expected_defaults = floorplan_mode_defaults(pdk, mode)

    refresh_pdn_defaults(floorplan, {"config_overrides": patch}, pdk)

    assert floorplan == expected
    assert {
        item.param: {"value": item.value, "default": item.default, "source": item.source}
        for item in resolved
        if item.param in FLOORPLAN_MODE_PARAMS
    } == {
        param: {"value": value, "default": value, "source": "default"}
        for param, value in expected_defaults.items()
    }


@pytest.mark.parametrize("mode", ["auto", "file"])
def test_mode_switch_restores_core_defaults_and_refresh_is_idempotent(
    tmp_path, floorplan, pdk, mode
):
    baseline = deepcopy(floorplan)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    core_section = {"margin": [2, 2], "utilitization": 0.4, "aspect_ratio": 1}
    io_placer_override = {"mode": "io_cell"}
    parameters = {
        "pdk": "ics55",
        "core": core_section,
        "config_overrides": {"floorplan": {"io_placer": io_placer_override}},
    }
    assert refresh_pdn_defaults(floorplan, parameters, pdk, config_dir=config_dir) is True
    chip = deepcopy(floorplan)
    assert chip != baseline
    expected_layers = (
        ["MET4", "MET5", "T4M2", "RDL"]
        if pdk.version == "v1"
        else ["MET3", "MET4", "MET5", "T4M2", "RDL"]
    )
    assert [
        stripe["routing_layer_name"] for stripe in chip["pdn_generator"]["stripe"]
    ] == expected_layers
    assert core_section["margin"] == [140, 140]
    assert chip["io_placer"]["io_cell"]["definition_file_path"] == "io_cell_definition.json"
    staged_def = config_dir / "io_cell_definition.json"
    shipped_def = _CONFIGS_DIR / "pdk" / pdk.config_variant / "io_cell" / "io_cell_definition.json"
    assert staged_def.read_bytes() == shipped_def.read_bytes()

    assert refresh_pdn_defaults(floorplan, parameters, pdk, config_dir=config_dir) is False
    assert floorplan == chip

    io_placer_override["mode"] = mode
    assert refresh_pdn_defaults(floorplan, parameters, pdk, config_dir=config_dir) is True
    assert floorplan == baseline
    assert core_section["margin"] == [2, 2]
    assert not staged_def.exists()
    assert refresh_pdn_defaults(floorplan, parameters, pdk, config_dir=config_dir) is False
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

    refresh_pdn_defaults(floorplan, {"config_overrides": patch}, pdk)
    floorplan["pdn_generator"].update(patch["floorplan"]["pdn_generator"])
    assert floorplan == expected


def test_explicit_core_margin_at_core_default_is_preserved_in_io_cell_mode(floorplan, pdk):
    core_section = {"margin": [2, 2], "utilitization": 0.4, "aspect_ratio": 1}
    parameters = {
        "pdk": "ics55",
        "core": core_section,
        "_param_sources": {"floorplan.core_margin": "ecc.toml"},
        "config_overrides": {"floorplan": {"io_placer": {"mode": "io_cell"}}},
    }

    assert refresh_pdn_defaults(floorplan, parameters, pdk) is False
    assert core_section["margin"] == [2, 2]
    assert floorplan["die_builder"]["margin"] == {
        "left_micron": 2.0,
        "right_micron": 2.0,
        "top_micron": 2.0,
        "bottom_micron": 2.0,
    }


def test_imported_custom_mesh_and_margin_are_not_overwritten(floorplan, pdk):
    floorplan["io_placer"]["mode"] = "io_cell"
    floorplan["pdn_generator"].update({"stripe": [], "connect_layers": []})
    custom_margin = {
        "left_micron": 25.0,
        "right_micron": 25.0,
        "top_micron": 25.0,
        "bottom_micron": 25.0,
    }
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
