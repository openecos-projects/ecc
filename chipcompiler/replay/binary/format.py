"""Shared ERB1 wire types, state columns and value bounds."""

GRID_FORMAT = "IIIBBqqqqqqI"
GRID_FIELDS = (
    "axis",
    "has_segment",
    "span_lo",
    "span_hi",
    "width",
    "bbox_pad",
    "origin",
    "pitch",
    "count",
)
FULL_KEYS = ("touched", "restored")
PATCH_KEYS = ("touched_add", "deleted_remove", "restored_add", "restored_remove")
NET = (None, "power", "signal", "pin")


def state_sections(checkpoint, incremental):
    if checkpoint or not incremental:
        yield FULL_KEYS, "deleted"
    if incremental:
        yield PATCH_KEYS, "deleted_add"


class BinaryLimit(ValueError):
    """The frame needs the JSON representation to preserve its contents."""


def bounded(value, maximum):
    if value > maximum:
        raise BinaryLimit(f"ERB1 limit exceeded: {value} > {maximum}")
    return value
