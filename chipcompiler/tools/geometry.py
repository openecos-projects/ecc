"""Geometry manifest fields shared by snapshot consumers."""

import json
import re
import shutil
from pathlib import Path

from chipcompiler.data.artifacts.geometry import (
    AUXILIARY_FILES as AUXILIARY_FILES,
)
from chipcompiler.data.artifacts.geometry import CLOCK_TREE_FILENAMES, CLOCK_TREE_SCHEMA_VERSION
from chipcompiler.data.artifacts.geometry import (
    CLOCK_TREE_FILES as CLOCK_TREE_FILES,
)
from chipcompiler.data.artifacts.geometry import (
    CORE_FILES as CORE_FILES,
)
from chipcompiler.data.artifacts.geometry import (
    GEOMETRY_FILES as GEOMETRY_FILES,
)
from chipcompiler.data.artifacts.geometry import (
    INSTANCING_COUNTS as INSTANCING_COUNTS,
)
from chipcompiler.data.artifacts.geometry import (
    INSTANCING_FILES as INSTANCING_FILES,
)
from chipcompiler.data.artifacts.geometry import (
    SCHEMA_BY_TEXT as SCHEMA_BY_TEXT,
)
from chipcompiler.data.artifacts.geometry import (
    SCHEMA_VERSIONS as SCHEMA_VERSIONS,
)
from chipcompiler.data.artifacts.geometry import (
    check_version as check_version,
)
from chipcompiler.data.artifacts.geometry import (
    manifest_version as manifest_version,
)
from chipcompiler.data.artifacts.geometry import (
    parse_manifest as parse_manifest,
)
from chipcompiler.data.artifacts.geometry import (
    read_manifest as read_manifest,
)
from chipcompiler.data.artifacts.geometry import (
    side_files as side_files,
)
from chipcompiler.data.artifacts.geometry import (
    validate_schema as validate_schema,
)
from chipcompiler.data.handshake.codec import REQ_FILE, load_request
from chipcompiler.data.types import StepEnum

SNAPSHOT_STEPS = frozenset(
    {
        StepEnum.PRE_FLOORPLAN,
        StepEnum.MACRO_PLACEMENT,
        StepEnum.POST_FLOORPLAN,
        StepEnum.PLACEMENT,
        StepEnum.CTS,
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


def copy_clock_tree(files: dict[str, Path], destination: Path) -> None:
    """Copy to new inodes before committing the marker or epoch manifest."""
    for key, name in CLOCK_TREE_FILENAMES.items():
        target = destination / name
        with files[key].open("rb") as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)
        target.chmod(0o644)


def attach_clock_tree(geometry: Path, fields: dict[str, str], files: dict[str, Path]) -> None:
    epoch = fields.get("active_epoch", "")
    if not epoch.isascii() or not epoch.isdigit() or int(epoch) <= 0:
        raise ValueError("Invalid geometry epoch")
    relative = Path("epochs") / epoch
    destination = geometry / relative
    if destination.resolve() != geometry.resolve() / relative or not destination.is_dir():
        raise ValueError("Missing or unsafe geometry epoch")
    if any(key in fields for key in CLOCK_TREE_FILES):
        raise ValueError("Cannot combine generated and native clock trees")
    copy_clock_tree(files, destination)
    for key, name in CLOCK_TREE_FILENAMES.items():
        fields[key] = (relative / name).as_posix()
    fields["clock_tree_schema_version"] = CLOCK_TREE_SCHEMA_VERSION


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
