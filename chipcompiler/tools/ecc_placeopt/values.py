"""Strict numeric and boolean parsers shared by PlaceOpt config/CLI builders."""

import math

UINT32_MAX = 0xFFFFFFFF


def positive_int(value: object, *, field_name: str, maximum: int | None = None) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"ecc-placeopt {field_name} must be a positive integer, got {value!r}")
    if isinstance(value, float):
        raise ValueError(f"ecc-placeopt {field_name} must be an integer, got {value!r}")
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"ecc-placeopt {field_name} must be an integer, got {value!r}") from exc
    if parsed <= 0:
        raise ValueError(f"ecc-placeopt {field_name} must be positive, got {value!r}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"ecc-placeopt {field_name} must be <= {maximum}, got {value!r}")
    return parsed


def finite_float(value: object, *, field_name: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"ecc-placeopt {field_name} must be numeric, got {value!r}")
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"ecc-placeopt {field_name} must be numeric, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"ecc-placeopt {field_name} must be finite, got {value!r}")
    return parsed


def bool_flag(value: object, *, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"ecc-placeopt {field_name} must be a bool or 0/1, got {value!r}")
