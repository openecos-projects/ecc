"""Schema and TOML editing for project declarations in ``ecc.toml``."""

from dataclasses import dataclass
from math import isfinite

FREQUENCY_ERROR = "design.frequency_mhz must be greater than 0"


@dataclass(frozen=True)
class ProjectField:
    key: str
    table: str
    name: str
    type: str
    list_value: bool = False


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
    ProjectField("pdk.external_paths", "pdk", "external_paths", "str", list_value=True),
    ProjectField("pdk.overrides.tech", "pdk.overrides", "tech", "str"),
    ProjectField("pdk.overrides.lefs", "pdk.overrides", "lefs", "str", list_value=True),
    ProjectField("pdk.overrides.libs", "pdk.overrides", "libs", "str", list_value=True),
    ProjectField("flow.preset", "flow", "preset", "str"),
    ProjectField("flow.no_clock", "flow", "no_clock", "bool"),
)

_FIELD_INDEX = {field.key: field for field in PROJECT_FIELDS}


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
        if field.table == "pdk.overrides" or field.key == "flow.no_clock":
            continue
        table = data.get(field.table)
        if not isinstance(table, dict) or field.name not in table:
            continue
        value = table[field.name]
        if field.list_value:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                errors[field.key] = f"{field.key} must be an array of strings"
        elif field.type == "float":
            if type(value) not in (int, float) or not isfinite(value) or value < 0:
                errors[field.key] = FREQUENCY_ERROR
        elif not isinstance(value, str):
            errors[field.key] = f"{field.key} must be a string"
    return errors


def parse_project_field_values(
    field: ProjectField, values: tuple[str, ...]
) -> str | float | bool | list[str]:
    if field.list_value:
        if not values or any(not value.strip() for value in values):
            raise ValueError(f"{field.key} requires one or more non-empty values")
        return list(values)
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
    if field.type == "float":
        try:
            parsed = float(value)
        except ValueError as exc:
            raise ValueError(f"{field.key} must be a number") from exc
        if not isfinite(parsed) or parsed <= 0:
            raise ValueError(f"{field.key} must be greater than zero")
        return parsed
    return value
