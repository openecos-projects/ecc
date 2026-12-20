"""Numeric values in persisted tool reports."""

from math import isfinite


def qor_number(value) -> int | float | None:
    """Parse a finite numeric metric value, normalizing percentage strings."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if text == "":
            return None
        percent = text.endswith("%")
        if percent:
            text = text[:-1].strip()
        text = text.replace(",", "")
        try:
            number = float(text)
        except ValueError:
            return None
        if percent:
            number = number / 100.0
    else:
        return None

    if not isfinite(number):
        return None
    return int(number) if number.is_integer() else number
