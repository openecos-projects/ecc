"""Wire-safe values for reports. Limits here bound transport, never quality."""

from math import inf, nextafter

from chipcompiler.analysis.quality.measurements import number

# JSON consumers use IEEE doubles even for layout coordinates.
MAX_SAFE_INTEGER = (1 << 53) - 1
MAX_ROWS = 64


def amount(value: object) -> int | float | None:
    n = number(value)
    return n if n is not None and n >= 0 else None


def percent(value: object) -> int | float | None:
    n = amount(value)
    # A product such as 100 * (sum / denominator) can round one ULP above
    # the endpoint. Preserve the reported number, rejecting larger excursions.
    return n if n is not None and n <= nextafter(100.0, inf) else None


def flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None
