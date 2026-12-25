"""Geometry manifest fields shared by snapshot consumers."""

from pathlib import Path

CORE_FILES = ("meta", "shapes", "owners", "payload", "names", "name_index", "sidmap")
AUXILIARY_FILES = (
    "delta",
    "layers",
    "sites",
    "masters",
    "vias",
    "grids",
    "connectivity",
    "nets",
    "buses",
    "groups",
)
INSTANCING_FILES = (
    "masters_geom",
    "masters_rects",
    "vias_geom",
    "vias_rects",
    "instances",
    "via_instances",
)
INSTANCING_COUNTS = ("instance_count", "via_instance_count", "master_geom_count", "via_geom_count")


def read_manifest(path: Path) -> dict[str, str]:
    fields = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            continue
        if key in fields:
            raise ValueError(f"Duplicate geometry manifest key: {key}")
        fields[key] = value.strip()
    return fields
