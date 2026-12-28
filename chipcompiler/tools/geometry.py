"""Geometry manifest fields shared by snapshot consumers."""

import json
import re
from pathlib import Path

from chipcompiler.data import SkippableStepEnum, StepEnum
from chipcompiler.data.handshake.files import REQ_FILE, load_request

SNAPSHOT_STEPS = frozenset(
    {
        StepEnum.PRE_FLOORPLAN,
        StepEnum.MACRO_PLACEMENT,
        StepEnum.POST_FLOORPLAN,
        StepEnum.PLACEMENT,
        SkippableStepEnum.DIFF_OPT,
        StepEnum.DIFF_SIZING,
        StepEnum.CTS,
        SkippableStepEnum.TIMING_OPT,
        StepEnum.LEGALIZATION,
        StepEnum.ROUTING,
        StepEnum.DRC,
        StepEnum.LVS,
        StepEnum.FILLER,
        StepEnum.RCX,
        StepEnum.STA,
        StepEnum.ANTENNA_CHECK,
        StepEnum.POWER_ANALYSIS,
        StepEnum.EMIR,
    }
)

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
    "wires",
)
INSTANCING_COUNTS = (
    "instance_count",
    "via_instance_count",
    "master_geom_count",
    "via_geom_count",
    "wire_count",
)
SCHEMA_VERSIONS = (1, 2)
SCHEMA_BY_TEXT = {str(version): version for version in SCHEMA_VERSIONS}
CLOCK_TREE_FILES = (
    "clock_tree_meta",
    "clock_tree_nodes",
    "clock_tree_edges",
    "clock_tree_timing",
    "clock_tree_strings",
)
GEOMETRY_FILES = frozenset(
    (*CORE_FILES, *AUXILIARY_FILES, *INSTANCING_FILES, *CLOCK_TREE_FILES, "view", "drc")
)
_OPTIONAL_NUMBERS = {
    "dirty_lod_tile_count",
    "dirty_lod_rebuild_candidate_count",
    "written_side_file_count",
    "reused_side_file_count",
}


def read_manifest(path: Path) -> dict[str, str]:
    return parse_manifest(path.read_text(encoding="utf-8"))


def parse_manifest(text: str) -> dict[str, str]:
    fields = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            continue
        if key in fields:
            raise ValueError(f"Duplicate geometry manifest key: {key}")
        fields[key] = value.strip()
    return fields


def check_version(version: int, key: str = "schema_version") -> None:
    if type(version) is not int or version not in SCHEMA_VERSIONS:
        raise ValueError(f"Unsupported {key}: {version}")


def manifest_version(fields: dict[str, str]) -> int:
    schema = fields.get("schema_version")
    if schema not in SCHEMA_BY_TEXT:
        raise ValueError(f"unsupported schema_version {schema!r}; expected 1 or 2")
    return SCHEMA_BY_TEXT[schema]


def validate_schema(fields: dict[str, str]) -> int:
    version = manifest_version(fields)
    counts = ("shape_count", "owner_count", "payload_size")
    if version == 2:
        if "view" in fields:
            raise ValueError("schema_version 2 must not contain view")
        counts += INSTANCING_COUNTS
    for key in (*counts, *(_OPTIONAL_NUMBERS & fields.keys())):
        _check_number(fields, key)
    return version


def _check_number(fields: dict[str, str], key: str) -> None:
    value = fields.get(key)
    if value is None:
        raise ValueError(f"manifest schema_version={fields['schema_version']} is missing {key}")
    if not (value.isascii() and value.isdigit()):
        raise ValueError(f"manifest {key} is not a non-negative integer")


def side_files(fields: dict[str, str]) -> set[str]:
    return set(GEOMETRY_FILES & fields.keys()) | {
        key for key in fields if key.startswith("display.")
    }


def validate_manifest(manifest: Path, *, require_drc: bool = False) -> dict[str, str]:
    """Validate the viewer contract without reading the binary tables."""
    if manifest.is_symlink() or manifest.parent.is_symlink():
        raise ValueError("Unsafe geometry manifest")
    fields = read_manifest(manifest)
    version = validate_schema(fields)
    required = CORE_FILES + (("view",) if version == 1 else (*INSTANCING_FILES, "grids"))
    if require_drc:
        required += ("drc",)
    if any(key in fields for key in CLOCK_TREE_FILES):
        required += CLOCK_TREE_FILES
    for key in required:
        if not fields.get(key):
            raise ValueError(f"manifest is missing {key}")
    root = manifest.parent.resolve()
    for key in side_files(fields):
        relative = Path(fields[key])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"manifest {key} is not a safe relative path")
        candidate = root / relative
        if candidate.resolve() != candidate or not candidate.is_file():
            raise ValueError(f"manifest {key} file is missing or unsafe: {candidate}")
    return fields


def sidecars_path(output: Path, attempt_id: str) -> Path:
    if not isinstance(attempt_id, str) or not re.fullmatch(
        r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", attempt_id
    ):
        raise ValueError("Invalid geometry attempt_id")
    path = output / "geometry_sidecars" / attempt_id
    if path.resolve() != output.resolve() / "geometry_sidecars" / attempt_id:
        raise ValueError("Unsafe geometry sidecars directory")
    return path


def declared_def(output: Path, relative: str) -> Path:
    if (
        not isinstance(relative, str)
        or not relative.endswith((".def", ".def.gz"))
        or relative.endswith((".pre_edit.def", ".pre_edit.def.gz"))
    ):
        raise ValueError(f"Invalid declared DEF: {relative}")
    path = Path(relative)
    if (
        path.is_absolute()
        or ".." in path.parts
        or (output / path).resolve() != output.resolve() / path
    ):
        raise ValueError(f"Unsafe declared DEF: {relative}")
    if not (output / path).is_file():
        raise ValueError(f"Missing declared DEF: {relative}")
    return output / path


def read_headless(manifest: Path, *, step: str | None = None) -> dict | None:
    """A missing marker permits DEF fallback; an invalid marker never does."""
    marker = manifest.with_name("headless.json")
    if marker.is_symlink() or marker.parent.is_symlink() or marker.parent.parent.is_symlink():
        raise ValueError("Unsafe geometry marker")
    if not marker.exists():
        return None
    data = json.loads(marker.read_text(encoding="utf-8"))
    output = manifest.parent.parent
    if (
        not isinstance(data, dict)
        or data.get("mode") != "headless"
        or type(data.get("schema_version")) is not int
        or data["schema_version"] != 2
        or data.get("ready") is not True
        or not isinstance(data.get("step"), str)
        or not data["step"]
        or (step is not None and data["step"] != step)
    ):
        raise ValueError("Invalid headless geometry marker")
    attempt_id = data.get("attempt_id")
    if not isinstance(attempt_id, str):
        raise ValueError("Invalid headless geometry attempt_id")
    sidecars = sidecars_path(output, attempt_id)
    if data.get("sidecars_dir") != sidecars.relative_to(output).as_posix() or not sidecars.is_dir():
        raise ValueError("Invalid headless geometry sidecars_dir")
    if data["step"] == StepEnum.DRC and not (sidecars / "geometry.drc.gdisplay").is_file():
        raise ValueError("Missing headless DRC display")
    directory = output.parent
    if (directory / REQ_FILE).exists():
        request = load_request(directory)
        if request.step != data["step"] or request.attempt_id != data["attempt_id"]:
            raise ValueError("Headless geometry request has been superseded")
    def_relative = data.get("def")
    if not isinstance(def_relative, str):
        raise ValueError("Invalid headless geometry def")
    declared_def(output, def_relative)
    return data


def is_geometry_artifact_ready(geometry_manifest: Path | None) -> bool:
    if geometry_manifest is None:
        return False
    if geometry_manifest.is_file():
        try:
            validate_manifest(geometry_manifest)
            return True
        except (OSError, ValueError, RuntimeError):
            pass
    try:
        return read_headless(geometry_manifest) is not None
    except (OSError, ValueError, RuntimeError):
        return False
