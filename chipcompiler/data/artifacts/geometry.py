"""Read the bounded metadata section of a native geometry display."""

import json
import struct
import zlib
from io import BytesIO
from pathlib import Path

HEADER = struct.Struct("<8sIIIIQQ")
MAX_METADATA = 1024 * 1024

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
CLOCK_TREE_FILENAMES = {
    f"clock_tree_{part}": f"geometry.clock_tree.{part}.bin"
    for part in ("meta", "nodes", "edges", "timing", "strings")
}
CLOCK_TREE_FILES = tuple(CLOCK_TREE_FILENAMES)
CLOCK_TREE_SCHEMA_VERSION = "1"
GEOMETRY_FILES = frozenset(
    (*CORE_FILES, *AUXILIARY_FILES, *INSTANCING_FILES, *CLOCK_TREE_FILES, "view", "drc")
)
_OPTIONAL_NUMBERS = {
    "dirty_lod_tile_count",
    "dirty_lod_rebuild_candidate_count",
    "written_side_file_count",
    "reused_side_file_count",
}


def native_clock_tree(directory: Path | None) -> dict[str, Path]:
    """An absent directory permits graph fallback; an incomplete export never does."""
    if directory is None or not (directory.exists() or directory.is_symlink()):
        return {}
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"Unsafe native clock tree directory: {directory}")
    files = {key: directory / name for key, name in CLOCK_TREE_FILENAMES.items()}
    for path in files.values():
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing, empty or unsafe native clock tree file: {path}")
    return files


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


def belongs_to_step(step_name: str, kind: str) -> bool:
    """Clock-tree helper extraction does not make Filler an RCX result stage."""
    return kind != "rcx" or step_name.casefold() == "rcx"


def metadata(path: Path, *, validate_index: bool = False) -> dict:
    """Read only the small catalog; sample/marker/path data stays native binary."""
    with path.open("rb") as stream:
        header = stream.read(HEADER.size)
        if len(header) != HEADER.size:
            raise ValueError("Truncated geometry display header")
        magic, version, encoding, size, record_size, count, index = HEADER.unpack(header)
        if magic != b"ECOSDSP1" or version != 1 or size > MAX_METADATA:
            raise ValueError("Unsupported geometry display header")
        length = path.stat().st_size
        start = HEADER.size + size
        if encoding == 1:
            valid = record_size == 32 and index == 0 and length == start + count * 32
        elif encoding == 2:
            valid = record_size == 0 and index >= start and length == index + (count + 1) * 8
        elif encoding == 3:
            valid = record_size == 0 and length > start
        else:
            valid = False
        if not valid:
            raise ValueError("Invalid geometry display size/index")
        document = json.loads(stream.read(size))
        if not isinstance(document, dict) or any(
            not isinstance(document.get(key), str) or not document[key]
            for key in ("kind", "key", "label")
        ):
            raise ValueError("Missing geometry display identity")
        if encoding in (2, 3) and validate_index:
            if encoding == 3:
                try:
                    decoded = zlib.decompress(stream.read())
                except zlib.error as error:
                    raise ValueError("Invalid compressed geometry display") from error
                if len(decoded) != index + (count + 1) * 8:
                    raise ValueError("Invalid decoded geometry display size/index")
                offsets = BytesIO(decoded)
                start = 0  # encoding 3 indexes the decoded records, not the file.
            else:
                offsets = stream
            offsets.seek(index)
            previous = struct.unpack("<Q", offsets.read(8))[0]
            if previous != 0:
                raise ValueError("Invalid first geometry display offset")
            remaining = count
            while remaining:
                size = min(remaining, 8192)
                for (offset,) in struct.iter_unpack("<Q", offsets.read(size * 8)):
                    if (
                        offset <= previous
                        or offset > index - start
                        or offset - previous > 64 * 1024 * 1024
                    ):
                        raise ValueError("Invalid geometry display record offset")
                    previous = offset
                remaining -= size
            if previous != index - start:
                raise ValueError("Invalid final geometry display offset")
        return document
