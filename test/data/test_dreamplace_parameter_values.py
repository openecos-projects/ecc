import pytest

from chipcompiler.data.parameter_schema import (
    lookup_schema,
    parse_cli_overrides,
    parse_toml_params,
    validate_schema_type,
    validate_value,
)


@pytest.mark.parametrize("field", ["use_bb", "macro_place_flag"])
@pytest.mark.parametrize("value,expected", [(0, 0), (1, 1), ("  AuTO ", "auto")])
def test_placement_auto_flags_round_trip(field, value, expected):
    key = f"place.{field}"
    assert parse_toml_params({"step": {"placement": {"place": {field: value}}}}) == (
        {f"placement:{key}": expected},
        [],
    )
    assert parse_cli_overrides([f"placement:{key}={value}"]) == ({f"placement:{key}": expected}, [])
    schema = lookup_schema(key)
    assert schema is not None
    assert validate_schema_type(value, schema) == (expected, None)
    assert validate_value(value, schema) == []


@pytest.mark.parametrize("field", ["use_bb", "macro_place_flag"])
@pytest.mark.parametrize("value", [True, 2, -1, 1.0, "yes"])
def test_placement_auto_flags_reject_other_values(field, value):
    key = f"place.{field}"
    assert parse_cli_overrides([f"placement:{key}={value}"])[1]
    assert parse_toml_params({"step": {"placement": {"place": {field: value}}}})[1]
    schema = lookup_schema(key)
    assert schema is not None
    assert validate_value(value, schema)
