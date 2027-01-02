from typing import Any

import pytest

from chipcompiler.cli.project.effective_config import _diverging_lower_keys
from chipcompiler.data.flow.controls import canonical_key
from chipcompiler.data.parameter_schema import config_patch
from chipcompiler.data.step_parameters import is_step_scoped
from chipcompiler.data.workspace.parameters import workspace_param_step
from chipcompiler.params import (
    PARAM_REGISTRY,
    ConfigTarget,
    ParamSchema,
    ResolvedParam,
    build_backend_overrides,
    build_config_overrides,
    build_pdk_overrides,
    is_known_key,
    list_groups,
    lookup_schema,
    parse_cli_overrides,
    parse_toml_params,
    parse_value,
    resolve_parameters,
    validate_schema_record,
    validate_value,
)


def _required_schema(key: str) -> Any:
    schema = lookup_schema(key)
    assert schema is not None
    return schema


REQUIRED_KEYS = [
    "design.frequency_mhz",
    "floorplan.core_util",
    "floorplan.core_margin",
    "floorplan.aspect_ratio",
    "cts.max_fanout",
    "place.target_density",
    "place.stop_overflow",
    "place.cell_padding_sites",
    "place.routability_opt_flag",
    "route.bottom_layer",
    "route.top_layer",
    "flow.run_analysis",
]


class TestSchemaRegistry:
    def test_registry_contains_all_required_keys(self):
        params = {s.param for s in PARAM_REGISTRY}
        for key in REQUIRED_KEYS:
            assert key in params, f"Missing key: {key}"

    def test_every_record_has_required_metadata(self):
        required = (
            "param",
            "group",
            "name",
            "type",
            "default",
            "applies",
            "description",
        )
        for schema in PARAM_REGISTRY:
            for field_name in required:
                assert hasattr(schema, field_name)
                val = getattr(schema, field_name, None)
                if field_name != "default":
                    assert val is not None, f"{schema.param} missing required field: {field_name}"
            assert (
                schema.maps_to or schema.config_target is not None or schema.pdk_target is not None
            )

    def test_optional_fields_present_when_relevant(self):
        for schema in PARAM_REGISTRY:
            if (
                schema.config_target is None
                and schema.type in ("float", "int")
                and schema.choices is None
            ):
                assert schema.range is not None, (
                    f"{schema.param}: numeric param without range or choices should have range"
                )

    def test_cli_keys_map_to_backend_names(self):
        density = _required_schema("place.target_density")
        assert density.config_target == ConfigTarget("placeopt", ("target_density",))

        fanout = _required_schema("cts.max_fanout")
        assert fanout.config_target == ConfigTarget("cts", ("max_fanout",))

        util = _required_schema("floorplan.core_util")
        assert util.maps_to == {"core": "utilitization"}

    def test_internal_keys_not_accepted_as_cli_keys(self):
        assert not is_known_key("Core.Utilitization")
        assert not is_known_key("Target density")
        assert not is_known_key("Max fanout")
        assert not is_known_key("Frequency max [MHz]")

    def test_schema_record_missing_required_fields_rejected(self):
        bad = ParamSchema(
            param="",
            group="",
            name="",
            type="int",
            default=0,
            applies="",
            maps_to="",
            description="",
        )
        errors = validate_schema_record(bad)
        assert len(errors) > 0

    def test_lookup_schema_returns_none_for_unknown(self):
        assert lookup_schema("nonexistent.key") is None

    def test_config_schema_has_direct_target(self):
        schema = _required_schema("cts.skew_bound")
        assert schema is not None
        assert schema.config_target is not None
        assert schema.config_target.config_key == "cts"
        assert schema.config_target.json_path == ("skew_bound",)

    def test_list_groups_returns_ordered_groups(self):
        groups = list_groups()
        assert "design" in groups
        assert "floorplan" in groups
        assert "cts" in groups
        assert "place" in groups
        assert "route" in groups
        assert "flow" in groups


class TestValueParsing:
    @pytest.mark.parametrize(
        "raw,ptype,expected",
        [
            ("0.65", "float", 0.65),
            ("42", "int", 42),
            ("true", "bool", True),
            ("false", "bool", False),
            ("MET5", "str", "MET5"),
            ("1.5,2.5", "list[float]", [1.5, 2.5]),
            ("1,2,3", "list[int]", [1, 2, 3]),
            ("a,b,c", "list[str]", ["a", "b", "c"]),
            ('["MET3", "MET4"]', "list[str]", ["MET3", "MET4"]),
        ],
    )
    def test_parse_value_correct_types(self, raw, ptype, expected):
        schema = _required_schema("place.target_density")
        schema = ParamSchema(
            param="test",
            group="test",
            name="test",
            type=ptype,
            default=None,
            applies="test",
            maps_to="test",
            description="test",
        )
        result = parse_value(raw, schema)
        assert result == expected

    def test_parse_json_value(self):
        schema = ParamSchema(
            param="test",
            group="test",
            name="test",
            type="json",
            default=[],
            applies="test",
            description="test",
        )
        assert parse_value('[{"name": "stage"}]', schema) == [{"name": "stage"}]

    def test_parse_int_rejects_alpha(self):
        schema = ParamSchema(
            param="test",
            group="test",
            name="test",
            type="int",
            default=0,
            applies="test",
            maps_to="test",
            description="test",
        )
        with pytest.raises(ValueError, match="expected int"):
            parse_value("abc", schema)

    def test_parse_float_rejects_alpha(self):
        schema = ParamSchema(
            param="test",
            group="test",
            name="test",
            type="float",
            default=0.0,
            applies="test",
            maps_to="test",
            description="test",
        )
        with pytest.raises(ValueError, match="expected float"):
            parse_value("not_a_number", schema)

    def test_range_validation_rejects_out_of_bounds(self):
        schema = _required_schema("place.target_density")
        errors = validate_value(1.2, schema)
        assert len(errors) > 0
        assert "out of range" in errors[0]

    def test_range_validation_accepts_in_bounds(self):
        schema = _required_schema("place.target_density")
        errors = validate_value(0.5, schema)
        assert errors == []

    def test_choice_validation_rejects_invalid(self):
        schema = _required_schema("timing_opt.hold_rc_mode")
        errors = validate_value("unknown", schema)
        assert len(errors) > 0
        assert "not in allowed choices" in errors[0]

    def test_choice_validation_accepts_valid(self):
        schema = _required_schema("route.top_layer")
        errors = validate_value("MET5", schema)
        assert errors == []

    def test_unknown_key_returns_error_in_cli_overrides(self):
        result, errors = parse_cli_overrides(["unknown.key=5"])
        assert len(errors) > 0
        assert "unknown parameter" in errors[0]

    def test_malformed_key_value_rejected(self):
        result, errors = parse_cli_overrides(["no_equals_sign"])
        assert len(errors) > 0
        assert "malformed" in errors[0]

    def test_out_of_range_value_rejected(self):
        result, errors = parse_cli_overrides(["place.target_density=1.2"])
        assert len(errors) > 0

    def test_type_mismatch_rejected(self):
        result, errors = parse_cli_overrides(["cts.max_fanout=abc"])
        assert len(errors) > 0


class TestSourceAwareResolution:
    def test_capture_and_sta_defaults_can_be_overridden(self):
        defaults = {
            "replay.enabled": True,
            "geometry.clock_tree": True,
            "sta.max_parallel_corners": 5,
        }
        resolved, errors = resolve_parameters()
        assert errors == []
        assert {r.param: r.value for r in resolved if r.param in defaults} == defaults

        resolved, errors = resolve_parameters(
            cli_overrides={
                "replay.enabled": False,
                "geometry.clock_tree": False,
                "sta.max_parallel_corners": 1,
            }
        )
        assert errors == []
        assert build_backend_overrides(resolved) == {
            "replay": {"enabled": False},
            "geometry": {"clock_tree": False},
        }
        assert build_config_overrides(resolved) == {"sta": {"max_parallel_corners": 1}}

    def test_default_source_when_no_overrides(self):
        resolved, errors = resolve_parameters()
        assert len(errors) == 0
        for rp in resolved:
            assert rp.source == "default"

    def test_toml_override_source(self):
        toml = {"place.target_density": 0.65}
        resolved, errors = resolve_parameters(toml_overrides=toml)
        assert errors == []
        density = next(r for r in resolved if r.param == "place.target_density")
        assert density.value == 0.65
        assert density.source == "ecc.toml"

    def test_cli_override_source(self):
        cli = {"place.target_density": 0.7}
        resolved, errors = resolve_parameters(cli_overrides=cli)
        assert errors == []
        density = next(r for r in resolved if r.param == "place.target_density")
        assert density.value == 0.7
        assert density.source == "cli"

    def test_cli_beats_toml(self):
        toml = {"place.target_density": 0.65}
        cli = {"place.target_density": 0.7}
        resolved, errors = resolve_parameters(toml_overrides=toml, cli_overrides=cli)
        assert errors == []
        density = next(r for r in resolved if r.param == "place.target_density")
        assert density.value == 0.7
        assert density.source == "cli"

    def test_invalid_toml_type_produces_error(self):
        toml = {"cts.max_fanout": "not_int"}
        resolved, errors = resolve_parameters(toml_overrides=toml)
        assert len(errors) > 0

    def test_float_rejected_for_int_schema(self):
        toml = {"cts.max_fanout": 16.5}
        resolved, errors = resolve_parameters(toml_overrides=toml)
        assert len(errors) > 0

    def test_bool_rejected_for_int_schema(self):
        toml = {"cts.max_fanout": True}
        resolved, errors = resolve_parameters(toml_overrides=toml)
        assert len(errors) > 0

    def test_int_accepted_for_float_schema(self):
        toml = {"place.target_density": 1}
        resolved, errors = resolve_parameters(toml_overrides=toml)
        assert errors == []
        density = next(r for r in resolved if r.param == "place.target_density")
        assert density.value == 1.0

    def test_int_in_range_accepted_for_float_schema(self):
        toml = {"floorplan.core_util": 1}
        resolved, errors = resolve_parameters(toml_overrides=toml)
        assert errors == []
        util = next(r for r in resolved if r.param == "floorplan.core_util")
        assert util.value == 1.0

    def test_fractional_margin_is_accepted_as_floats(self):
        toml = {"floorplan.core_margin": [2.5, 3]}
        resolved, errors = resolve_parameters(toml_overrides=toml)
        assert errors == []
        margin = next(item for item in resolved if item.param == "floorplan.core_margin")
        assert margin.value == [2.5, 3.0]

    def test_str_rejected_for_int_schema(self):
        toml = {"cts.max_fanout": "abc"}
        resolved, errors = resolve_parameters(toml_overrides=toml)
        assert len(errors) > 0

    def test_manifest_bool_string_coerced(self):
        manifest = {"flow.run_analysis": "false"}
        resolved, errors = resolve_parameters(manifest_overrides=manifest)
        assert errors == []
        rp = next(r for r in resolved if r.param == "flow.run_analysis")
        assert rp.value is False
        assert rp.source == "project.json"

    def test_manifest_bad_bool_produces_error(self):
        manifest = {"flow.run_analysis": "maybe"}
        resolved, errors = resolve_parameters(manifest_overrides=manifest)
        assert len(errors) > 0


class TestBackendMapping:
    def test_flat_key_mapping(self):
        schema = _required_schema("place.target_density")
        rp = ResolvedParam(
            param="place.target_density",
            value=0.65,
            default=0.8,
            source="cli",
            schema=schema,
        )
        assert build_backend_overrides([rp]) == {}
        # A step-scoped value replays per step, never onto the workspace baseline.
        assert build_config_overrides([rp]) == {}
        assert config_patch([rp]) == {"placeopt": {"target_density": 0.65}}

    def test_nested_key_mapping(self):
        schema = _required_schema("floorplan.core_util")
        rp = ResolvedParam(
            param="floorplan.core_util",
            value=0.45,
            default=0.4,
            source="cli",
            schema=schema,
        )
        result = build_backend_overrides([rp])
        assert result == {"core": {"utilitization": 0.45}}

    def test_nested_list_mapping(self):
        schema = _required_schema("floorplan.core_margin")
        rp = ResolvedParam(
            param="floorplan.core_margin",
            value=(3, 3),
            default=(2, 2),
            source="cli",
            schema=schema,
        )
        result = build_backend_overrides([rp])
        assert result == {"core": {"margin": (3, 3)}}

    def test_string_key_mapping(self):
        schema = _required_schema("route.top_layer")
        rp = ResolvedParam(
            param="route.top_layer",
            value="MET4",
            default="MET5",
            source="cli",
            schema=schema,
        )
        assert build_backend_overrides([rp]) == {}
        assert build_config_overrides([rp]) == {
            "routing": {"RT": {"-top_routing_layer": "MET4"}},
            "placeopt": {"gpugr_top_routing_layer": "MET4"},
        }

    def test_flow_bool_top_level_mapping(self):
        schema = _required_schema("flow.run_analysis")
        rp = ResolvedParam(
            param="flow.run_analysis",
            value=False,
            default=True,
            source="cli",
            schema=schema,
        )
        result = build_backend_overrides([rp])
        assert result == {"run_analysis": False}

    def test_default_values_excluded(self):
        resolved, _ = resolve_parameters()
        result = build_backend_overrides(resolved)
        assert result == {}

    def test_config_overrides_omit_defaults(self):
        resolved, errors = resolve_parameters(toml_overrides={"cts.skew_bound": "0.05"})
        assert errors == []
        assert build_config_overrides(resolved) == {"cts": {"skew_bound": "0.05"}}

    def test_mapping_does_not_mutate_schema_defaults(self):
        schema = _required_schema("place.target_density")
        original_default = schema.default
        rp = ResolvedParam(
            param="place.target_density",
            value=0.65,
            default=original_default,
            source="cli",
            schema=schema,
        )
        build_backend_overrides([rp])
        assert schema.default == original_default

    @pytest.mark.parametrize("schema", PARAM_REGISTRY, ids=lambda schema: schema.param)
    def test_every_schema_default_survives_all_mapping_paths(self, schema):
        """Every registered parameter must be safe through resolution and projections."""
        resolved, errors = resolve_parameters(cli_overrides={schema.param: schema.default})
        assert errors == []
        rp = next(item for item in resolved if item.param == canonical_key(schema.param))

        backend = build_backend_overrides([rp])
        config = config_patch([rp])
        assert build_config_overrides([rp]) == ({} if is_step_scoped(schema) else config)
        pdk = build_pdk_overrides([rp])
        assert isinstance(backend, dict)
        assert isinstance(config, dict)
        assert isinstance(pdk, dict)
        if schema.config_target is not None and schema.maps_to is None:
            assert config
            assert backend == {}
        elif schema.pdk_target is not None:
            assert pdk == {schema.pdk_target: schema.default}
            assert backend == {}
        else:
            assert backend

    @pytest.mark.parametrize("schema", PARAM_REGISTRY, ids=lambda schema: schema.param)
    def test_every_schema_is_safe_in_divergence_projection(self, schema):
        diverging, compared = _diverging_lower_keys(
            {schema.param: schema.default}, lambda _key: (None, False)
        )

        assert diverging == []
        if schema.maps_to is None:
            assert compared == set()
        elif isinstance(schema.maps_to, str):
            assert compared == {schema.maps_to}
        else:
            assert compared == {f"{parent}.{child}" for parent, child in schema.maps_to.items()}


class TestCliOverrides:
    def test_repeatable_set(self):
        result, errors = parse_cli_overrides(
            [
                "placement:place.target_density=0.65",
                "cts.max_fanout=16",
            ]
        )
        assert errors == []
        assert result == {"placement:place.target_density": 0.65, "cts.max_fanout": 16}

    def test_malformed_rejected(self):
        result, errors = parse_cli_overrides(["noequals"])
        assert len(errors) > 0

    def test_unknown_key_rejected(self):
        result, errors = parse_cli_overrides(["bogus.key=5"])
        assert len(errors) > 0

    def test_raw_backend_key_rejected(self):
        result, errors = parse_cli_overrides(["Target density=0.5"])
        assert len(errors) > 0

    def test_invalid_value_does_not_produce_override(self):
        result, errors = parse_cli_overrides(["placement:place.target_density=1.5"])
        assert "placement:place.target_density" not in result
        assert len(errors) > 0


class TestTomlParams:
    def test_flat_toml_parsing(self):
        table = {"step": {"placement": {"place": {"target_density": 0.65}}}}
        flat, errors = parse_toml_params(table)
        assert errors == []
        assert flat == {"placement:place.target_density": 0.65}

    def test_nested_toml_parsing(self):
        flat, errors = parse_toml_params({"floorplan": {"die_builder": {"mode": "die_size"}}})
        assert errors == []
        assert flat == {"floorplan.die_builder.mode": "die_size"}

    def test_unknown_toml_key_rejected(self):
        table = {"bogus": {"key": 5}}
        flat, errors = parse_toml_params(table)
        assert len(errors) > 0
        assert "unknown parameter" in errors[0]

    def test_non_table_toml_section_rejected(self):
        table = {"place": "not_a_table"}
        flat, errors = parse_toml_params(table)
        assert len(errors) > 0


def test_every_param_registry_entry_has_an_explicit_description():
    descriptions = {schema.param: schema.description for schema in PARAM_REGISTRY}

    assert all(description.strip() for description in descriptions.values())
    assert not any("configuration field" in description for description in descriptions.values())


class TestQoRScoringParams:
    """qor.profile / qor.power_budget_w are part of the ecc param vocabulary.

    The QoR engine reads them from home/params.toml; they write no tool config
    and invalidate no step (output_only).
    """

    def test_qor_params_are_registered_and_analysis_only(self):
        for key in ("qor.profile", "qor.power_budget_w"):
            schema = _required_schema(key)
            assert schema.output_only is True
            assert workspace_param_step(schema) is None

    def test_qor_profile_rejects_unknown_profiles(self):
        schema = _required_schema("qor.profile")
        assert validate_value("timing_critical", schema) == []
        assert any("qor.profile" in error for error in validate_value("speed_demon", schema))

    def test_qor_power_budget_rejects_negative_values(self):
        schema = _required_schema("qor.power_budget_w")
        assert validate_value(0.5, schema) == []
        assert validate_value(0.0, schema) == []
        assert any("qor.power_budget_w" in error for error in validate_value(-1.0, schema))
