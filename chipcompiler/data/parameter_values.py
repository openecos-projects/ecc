"""Value codecs and validation for the public parameter schema."""

import json
import math
from typing import cast

from chipcompiler.data.config_params.common import ParamSchema
from chipcompiler.data.config_params.emir import technology_file_problem
from chipcompiler.data.config_params.sizer import is_placement_wire_value

_AUTO_FLAGS = {"place.use_bb", "place.macro_place_flag"}


def validate_schema_type(value: object, schema: ParamSchema) -> tuple[object, str | None]:
    # An unset default is also valid in exported, resolved workspace parameters.
    if value is None and schema.default is None:
        return None, None
    key, ptype = schema.param, schema.type
    if key in _AUTO_FLAGS:
        if isinstance(value, str):
            value = value.strip().lower()
            if value == "auto":
                return value, None
            if value in {"0", "1"}:
                return int(value), None
        if type(value) is int and value in (0, 1):
            return value, None
        return value, f"expected 0, 1 or auto for {key}, got {value!r}"
    if ptype == "int":
        return (
            (value, None)
            if isinstance(value, int) and not isinstance(value, bool)
            else (value, f"expected int for {key}, got {type(value).__name__}")
        )
    if ptype == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return value, f"expected float for {key}, got {type(value).__name__}"
        try:
            return float(value), None
        except OverflowError:
            return value, f"expected float for {key}, value too large to represent"
    if ptype == "bool":
        if isinstance(value, bool):
            return value, None
        if isinstance(value, str) and value.lower() in {"true", "1", "yes", "false", "0", "no"}:
            return value.lower() in {"true", "1", "yes"}, None
        return value, f"expected bool for {key}, got {type(value).__name__}"
    if ptype == "str":
        return (
            (value, None)
            if isinstance(value, str)
            else (value, f"expected str for {key}, got {type(value).__name__}")
        )
    if ptype.startswith("list["):
        if not isinstance(value, list):
            return value, f"expected list for {key}, got {type(value).__name__}"
        element_type = ptype[5:-1]
        for index, item in enumerate(value):
            if element_type == "str":
                valid = isinstance(item, str)
            elif element_type == "int":
                valid = isinstance(item, int) and not isinstance(item, bool)
            else:
                valid = isinstance(item, (int, float)) and not isinstance(item, bool)
            if not valid:
                return (
                    value,
                    f"expected {ptype} for {key}, element {index} is {type(item).__name__}",
                )
        if element_type == "float":
            try:
                return [float(item) for item in cast(list[int | float], value)], None
            except OverflowError:
                return value, f"expected list[float] for {key}, value too large to represent"
        return value, None
    if ptype == "json":
        return (
            (value, None)
            if isinstance(value, (dict, list))
            else (value, f"expected JSON object or array for {key}, got {type(value).__name__}")
        )
    return value, None


def parse_value(raw: str, schema: ParamSchema) -> object:
    if schema.param in _AUTO_FLAGS:
        parsed, error = validate_schema_type(raw, schema)
        if error:
            raise ValueError(error)
        return parsed
    if schema.type in {"int", "float"}:
        try:
            return int(raw) if schema.type == "int" else float(raw)
        except ValueError as exc:
            raise ValueError(f"expected {schema.type} for {schema.param}, got '{raw}'") from exc
    if schema.type == "bool":
        low = raw.lower()
        if low in {"true", "1", "yes"}:
            return True
        if low in {"false", "0", "no"}:
            return False
        raise ValueError(f"expected bool for {schema.param}, got '{raw}'")
    if schema.type == "str":
        return raw
    if schema.type.startswith("list["):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parts = [part.strip() for part in raw.strip("[]() ").split(",") if part.strip()]
            element_type = schema.type[5:-1]
            try:
                parsed = (
                    [int(part) for part in parts]
                    if element_type == "int"
                    else [float(part) for part in parts]
                    if element_type == "float"
                    else parts
                )
            except ValueError as exc:
                raise ValueError(f"expected {schema.type} for {schema.param}, got '{raw}'") from exc
        value, error = validate_schema_type(parsed, schema)
        if error:
            raise ValueError(error)
        return value
    if schema.type == "json":
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"expected JSON for {schema.param}, got '{raw}'") from exc
    raise ValueError(f"unsupported type '{schema.type}' for {schema.param}")


def validate_value(
    value: object,
    schema: ParamSchema,
    pdk: str | None = None,
    *,
    resolved: bool = False,
    check_files: bool = True,
) -> list[str]:
    """Validate edits strictly and allow unset defaults in resolved records.

    Absent placement RC fields are represented by zero in historical projections.
    An explicit zero would make the placement RC model invalid.
    """
    if schema.param == "emir.technology_file_path":
        _, error = validate_schema_type(value, schema)
        if error:
            return [error]
        if resolved and value == "":
            return []
        # Availability matters for explicit edits and active preflight only.
        problem = technology_file_problem(value, check_file=check_files and not resolved)
        return [problem] if problem else []
    if is_placement_wire_value(schema):
        number, error = validate_schema_type(value, schema)
        if error:
            return [error]
        if (
            isinstance(number, float)
            and math.isfinite(number)
            and number <= 0
            and not (resolved and number == schema.default)
        ):
            return [f"value {value} must be positive for {schema.param}"]
    if value is None and schema.default is None:
        return []
    if schema.param in _AUTO_FLAGS:
        _, error = validate_schema_type(value, schema)
        return [error] if error else []
    errors = []
    if schema.range is not None:
        lo, hi = schema.range
        if schema.type in {"list[int]", "list[float]"}:
            if not isinstance(value, list):
                errors.append(f"value {value!r} is not a numeric list for {schema.param}")
            else:
                for index, item in enumerate(value):
                    if not isinstance(item, (int, float)) or isinstance(item, bool):
                        errors.append(
                            f"element {index} ({item!r}) is not numeric for {schema.param}"
                        )
                    elif item < lo or (hi is not None and item > hi):
                        errors.append(
                            f"element {index} ({item}) out of range [{lo}, {hi}] for {schema.param}"
                        )
        elif not isinstance(value, (int, float)) or isinstance(value, bool):
            errors.append(f"value {value!r} is not numeric for {schema.param}")
        elif value < lo or (hi is not None and value > hi):
            errors.append(f"value {value} out of range [{lo}, {hi}] for {schema.param}")
    if not errors and _has_non_finite_number(value):
        # NaN compares false with both bounds, and a parameter without a range
        # has no bound to fail: neither NaN nor an infinity is a usable value.
        problem = (
            "contains a non-finite number" if isinstance(value, list) else "is not a finite number"
        )
        errors.append(f"value {value} {problem} for {schema.param}")
    choices = schema.choices_for(pdk)
    if choices is not None and str(value) not in choices:
        errors.append(f"value '{value}' not in allowed choices {choices} for {schema.param}")
    return errors


def _has_non_finite_number(value: object) -> bool:
    """True for a NaN or infinite float, also as an element of a list value."""
    items = value if isinstance(value, (list, tuple)) else (value,)
    return any(isinstance(item, float) and not math.isfinite(item) for item in items)
