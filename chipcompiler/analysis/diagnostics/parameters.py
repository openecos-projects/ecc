"""Read-only projections of persisted experiment parameters."""

import tomllib
from pathlib import Path

from chipcompiler.utility.json import JsonObject


def read_toml(path: Path) -> JsonObject:
    try:
        with path.open("rb") as stream:
            return JsonObject(tomllib.load(stream))
    except (OSError, ValueError):
        return JsonObject()


def core_utilization(params: JsonObject) -> float | None:
    core = params.get_obj("core")
    for value in (
        core.get_number("utilitization"),  # Persisted workspace spelling.
        core.get_number("utilization"),
        params.get_obj("floorplan").get_number("core_util"),
        params.get_number("floorplan.core_util"),
        params.get_number("core_utilization"),
    ):
        if value is not None and 0.01 <= value <= 1:
            return value
    return None
