"""Schema and TOML editing for project declarations in ``ecc.toml``."""

from collections.abc import Sequence
from dataclasses import dataclass
from math import isfinite

FREQUENCY_ERROR = "design.frequency_mhz must be greater than 0"
FREQUENCY_TYPE_ERROR = "design.frequency_mhz must be a number"


@dataclass(frozen=True)
class ProjectField:
    key: str
    table: str
    name: str
    type: str
    list_value: bool = False
    allow_empty: bool = False


PROJECT_FIELDS = (
    ProjectField("design.name", "design", "name", "str"),
    ProjectField("design.top", "design", "top", "str"),
    ProjectField("design.rtl", "design", "rtl", "str", list_value=True),
    ProjectField("design.netlist", "design", "netlist", "str"),
    ProjectField("design.golden_netlist", "design", "golden_netlist", "str"),
    ProjectField("design.def", "design", "def", "str"),
    ProjectField("design.sdc", "design", "sdc", "str"),
    ProjectField("design.spef", "design", "spef", "str"),
    ProjectField("design.clock_port", "design", "clock_port", "str"),
    ProjectField("design.frequency_mhz", "design", "frequency_mhz", "float"),
    ProjectField("pdk.name", "pdk", "name", "str"),
    ProjectField("pdk.root", "pdk", "root", "str"),
    ProjectField("pdk.overrides.tech", "pdk.overrides", "tech", "str"),
    ProjectField("pdk.overrides.lefs", "pdk.overrides", "lefs", "str", list_value=True),
    ProjectField("pdk.overrides.libs", "pdk.overrides", "libs", "str", list_value=True),
    ProjectField("pdk.overrides.gds", "pdk.overrides", "gds", "str", list_value=True),
    ProjectField("pdk.overrides.mapping_file", "pdk.overrides", "mapping_file", "str"),
    ProjectField("pdk.overrides.sdc", "pdk.overrides", "sdc", "str"),
    ProjectField("pdk.overrides.spef", "pdk.overrides", "spef", "str"),
    ProjectField("flow.preset", "flow", "preset", "str"),
    ProjectField("flow.no_clock", "flow", "no_clock", "bool"),
    ProjectField("flow.klayout_signoff", "flow", "klayout_signoff", "bool"),
    ProjectField("flow.lec_engine", "flow", "lec_engine", "str"),
    ProjectField("flow.skip_steps", "flow", "skip_steps", "str", list_value=True, allow_empty=True),
    ProjectField(
        "flow.insert_steps", "flow", "insert_steps", "str", list_value=True, allow_empty=True
    ),
    ProjectField("flow.max_parallel_steps", "flow", "max_parallel_steps", "int"),
)

_FIELD_INDEX = {field.key: field for field in PROJECT_FIELDS}


def declaration_errors(data: dict) -> list[str]:
    """Validate the shape before the parser extracts typed project values."""
    tables = {"project", "design", "pdk", "flow", "params", "macros"}
    errors = []
    for name, table in data.items():
        if name not in tables:
            errors.append(f"unknown table [{name}]; valid tables: {', '.join(sorted(tables))}")
            continue
        if name not in {"design", "pdk", "flow"}:
            continue
        if not isinstance(table, dict):
            continue
        keys = {
            field.key.split(".")[1] for field in PROJECT_FIELDS if field.key.startswith(name + ".")
        }
        for key in sorted(table.keys() - keys):
            if (name, key) != ("flow", "run"):  # Dedicated legacy diagnostic.
                errors.append(f"unknown key {name}.{key}; valid keys: {', '.join(sorted(keys))}")
    return errors


def lookup_project_field(key: str) -> ProjectField | None:
    return _FIELD_INDEX.get(key)


def project_field_type_errors(data: dict) -> dict[str, str]:
    """Validate declared TOML types before they can be normalized to defaults."""
    errors = {}
    for section in ("design", "pdk", "flow", "params"):
        if section in data and not isinstance(data[section], dict):
            errors[section] = f"[{section}] must be a TOML table"
    for field in PROJECT_FIELDS:
        # Flow policy and PDK overrides already have their own validators.
        if field.table == "pdk.overrides" or field.key in {
            "flow.no_clock",
            "flow.klayout_signoff",
            "flow.max_parallel_steps",
        }:
            continue
        table = data.get(field.table)
        if not isinstance(table, dict) or field.name not in table:
            continue
        value = table[field.name]
        if field.list_value:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                errors[field.key] = f"{field.key} must be an array of strings"
        elif field.type == "float":
            if type(value) not in (int, float):
                errors[field.key] = FREQUENCY_TYPE_ERROR
            elif not isfinite(value) or value < 0:
                errors[field.key] = FREQUENCY_ERROR
        elif not isinstance(value, str):
            errors[field.key] = f"{field.key} must be a string"
    return errors


def validate_project_field_value(field: ProjectField, value: str | list[str]) -> str | list[str]:
    if field.key == "flow.lec_engine":
        from chipcompiler.rtl2gds import resolve_lec_engine

        return resolve_lec_engine({"lec_engine": value}).value
    if field.key == "flow.skip_steps":
        from chipcompiler.rtl2gds import normalize_skip_steps

        return list(normalize_skip_steps(value))
    if field.key == "flow.insert_steps":
        from chipcompiler.rtl2gds import resolve_insert_steps

        return list(resolve_insert_steps({"insert_steps": value}))
    return value


def parse_project_field_values(
    field: ProjectField, values: tuple[str, ...]
) -> str | int | float | bool | list[str]:
    if field.list_value:
        if field.allow_empty and values == ("[]",):
            return validate_project_field_value(field, [])
        if not values or any(not value.strip() for value in values):
            raise ValueError(f"{field.key} requires one or more non-empty values")
        return validate_project_field_value(field, list(values))
    if len(values) != 1:
        raise ValueError(f"{field.key} requires exactly one value")
    value = values[0].strip()
    if not value:
        raise ValueError(f"{field.key} must not be empty")
    if field.type == "bool":
        normalized = value.lower()
        if normalized not in ("true", "false"):
            raise ValueError(f"{field.key} must be true or false")
        return normalized == "true"
    if field.type == "int":
        try:
            parsed_int = int(value)
        except ValueError as exc:
            raise ValueError(f"{field.key} must be an integer") from exc
        if parsed_int <= 0:
            raise ValueError(f"{field.key} must be greater than zero")
        return parsed_int
    if field.type == "float":
        try:
            parsed = float(value)
        except ValueError as exc:
            raise ValueError(f"{field.key} must be a number") from exc
        if not isfinite(parsed) or parsed <= 0:
            raise ValueError(f"{field.key} must be greater than zero")
        return parsed
    return validate_project_field_value(field, value)


def update_design_rtl_list(
    data: dict[str, object],
    *,
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
) -> list[str]:
    """Validate ``design.rtl`` in parsed TOML *data* and apply add/remove edits."""
    design = data.get("design")
    if design is None:
        current: object = []
    elif isinstance(design, dict):
        current = design.get("rtl", [])
    else:
        raise ValueError("design must be a table")
    if not isinstance(current, list) or not all(isinstance(value, str) for value in current):
        raise ValueError("design.rtl must be a string list")
    result = [*current, *(value for value in add if value not in current)]
    return [value for value in result if value not in remove]
