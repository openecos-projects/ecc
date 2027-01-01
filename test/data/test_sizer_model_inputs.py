"""PlaceOpt calibration is editable, but unsuitable for automatic design optimization."""

import math
import tomllib
from dataclasses import replace

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data.config_params.capabilities import parameter_support, recommendation_allowed
from chipcompiler.data.config_params.sizer import is_model_input, is_placement_wire_value
from chipcompiler.data.parameter_schema import (
    build_config_overrides,
    lookup_schema,
    parse_cli_overrides,
    parse_toml_params,
    resolve_parameters,
    validate_value,
)
from chipcompiler.data.workspace.config_overrides import CONFIG_OVERRIDES_KEY
from chipcompiler.params.journal import WORKSPACE_PARAM_OVERRIDES_KEY, invalid_carried_parameters

_RESISTANCE = "timing_opt.placement_wire_resistance_ohm_per_um"
_CAPACITANCE = "timing_opt.placement_wire_capacitance_pf_per_um"
_WIRE_VALUES = (_RESISTANCE, _CAPACITANCE)
_CALIBRATION = (
    "timing_opt.vt_suffixes",
    "timing_opt.setup_global_routing_rc",
    "timing_opt.global_routing_rc",
    "timing_opt.placement_wire_rc_corner",
    *_WIRE_VALUES,
)


@pytest.mark.parametrize("key", _CALIBRATION)
def test_calibration_target_is_excluded_from_suggestions(key):
    schema = lookup_schema(key)
    assert schema and schema.config_target
    assert is_model_input(schema)
    assert is_placement_wire_value(schema) == (key in _WIRE_VALUES)
    assert not parameter_support(schema)["recommendable"]
    assert not recommendation_allowed(key)
    # Decide by the registered destination, even with another public spelling.
    assert is_model_input(replace(schema, param="alias"))
    other_target = replace(schema.config_target, config_key="unrelated")
    assert not is_model_input(replace(schema, config_target=other_target))


@pytest.mark.parametrize(
    ("key", "native"),
    [("timing_opt.hold_margin", "supported"), ("timing_opt.hold_rc_mode", "unknown")],
)
def test_algorithm_controls_remain_available(key, native):
    schema = lookup_schema(key)
    assert schema and not is_model_input(schema)
    support = parameter_support(schema)
    assert support["recommendable"] and support["native"] == native
    assert recommendation_allowed(key)


@pytest.mark.parametrize("key", _WIRE_VALUES)
@pytest.mark.parametrize("value", [-1.0, -0.0, 0, math.nan, math.inf, -math.inf])
def test_explicit_wire_values_must_be_positive_and_finite(key, value):
    schema = lookup_schema(key)
    assert schema and validate_value(value, schema)
    for result, errors in (
        parse_cli_overrides([f"{key}={value}"]),
        parse_toml_params({"timing_opt": {schema.name: value}}),
    ):
        assert not result
        assert errors and key in errors[0]
    if value != 0:
        assert validate_value(value, schema, resolved=True)


@pytest.mark.parametrize("key", _WIRE_VALUES)
@pytest.mark.parametrize("value", [False, True, None, "0.25", 10**500])
def test_typed_wire_edits_require_representable_numbers(key, value):
    schema = lookup_schema(key)
    assert schema and validate_value(value, schema)


@pytest.mark.parametrize("key", _WIRE_VALUES)
def test_unset_and_configured_rc_survive_projection_and_workspace_carry(key):
    schema = lookup_schema(key)
    assert schema and schema.default == 0.0
    resolved, errors = resolve_parameters()
    assert not errors and "optimization" not in build_config_overrides(resolved)
    for value in (schema.default, 0.015):
        resolved, errors = resolve_parameters(cli_overrides={key: value})
        assert not errors
        patch = build_config_overrides(resolved)
        assert schema.config_target
        target = schema.config_target
        assert (
            patch["optimization"]["hold_stage"]["placement_wire_rc"][target.json_path[-1]] == value
        )
        carried = {
            CONFIG_OVERRIDES_KEY: patch,
            WORKSPACE_PARAM_OVERRIDES_KEY: [{"key": key, "value": value}],
        }
        assert not invalid_carried_parameters(carried, pdk=None)
    assert invalid_carried_parameters(
        {WORKSPACE_PARAM_OVERRIDES_KEY: [{"key": key, "value": -1.0}]}, pdk=None
    )


def test_param_apply_rejects_invalid_batch_and_preserves_manual_calibration(
    tmp_path, minimal_ics55_pdk_factory, capsys
):
    project = tmp_path / "probe"
    assert cli_main.run(["init", str(project)]) == 0
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    config = project / "ecc.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace('root = ""', f'root = "{pdk}"'),
        encoding="utf-8",
    )

    def apply(*changes):
        arguments = [arg for pair in changes for arg in ("--set", pair)]
        return cli_main.run(["param", "apply", *arguments, "--project", str(project), "--plain"])

    assert (
        apply(
            "timing_opt.hold_rc_mode=placement",
            "timing_opt.placement_wire_rc_corner=min",
            f"{_RESISTANCE}=0.12",
            f"{_CAPACITANCE}=0.0003",
        )
        == 0
    )
    capsys.readouterr()
    before = config.read_bytes()
    saved = tomllib.loads(before.decode())["params"]["timing_opt"]
    assert saved["placement_wire_resistance_ohm_per_um"] == 0.12
    assert saved["placement_wire_capacitance_pf_per_um"] == 0.0003
    for key in _WIRE_VALUES:
        for invalid in ("0", "-1", "nan", "inf"):
            assert apply("timing_opt.hold_margin=0.2", f"{key}={invalid}") == 1
            message = capsys.readouterr().out
            assert "invalid_parameter_patch" in message and key in message
            assert config.read_bytes() == before
