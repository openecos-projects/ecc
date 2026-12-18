"""Publish native display assets as immutable members of the current geometry snapshot."""

import filecmp
import json
import logging
import re
import shutil
import struct
import uuid
from contextlib import suppress
from pathlib import Path

from chipcompiler.utility import json_read
from chipcompiler.utility.compressed_io import link_or_copy_atomic
from chipcompiler.utility.file import write_text_atomic
from chipcompiler.utility.path import resolve_within
from chipcompiler.utility.workspace_lock import workspace_lock

HEADER = struct.Struct("<8sIIIIQQ")
MAX_METADATA = 1024 * 1024
logger = logging.getLogger(__name__)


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
        if encoding == 2 and validate_index:
            stream.seek(index)
            previous = struct.unpack("<Q", stream.read(8))[0]
            if previous != 0:
                raise ValueError("Invalid first geometry display offset")
            remaining = count
            while remaining:
                size = min(remaining, 8192)
                for (offset,) in struct.iter_unpack("<Q", stream.read(size * 8)):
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


def step_geometry(step) -> Path | None:
    output = getattr(step, "output", None)
    if manifest := getattr(output, "geometry_manifest", None):
        return Path(manifest)
    database = getattr(output, "db", None)
    if database and Path(database).suffix == ".edb":
        return Path(database)
    return None


def display_manifest(step) -> Path | None:
    geometry = step_geometry(step)
    if geometry is not None and geometry.suffix == ".edb":
        return geometry.with_name("display.manifest")
    return geometry


def _database_dbu(step, database: Path, started_ns: int) -> int:
    feature = getattr(getattr(step, "feature", None), "db", None)
    summary = (
        json_read(feature)
        if feature and Path(feature).is_file() and Path(feature).stat().st_mtime_ns >= started_ns
        else {}
    )
    layout = summary.get("Design Layout")
    dbu = layout.get("design_dbu") if isinstance(layout, dict) else None
    if type(dbu) is not int or dbu <= 0:
        from chipcompiler.tools.ecc.eccdb_module import database_type

        dbu = (
            database_type().open_binary(database, load_mask="global_only").info()["dbu_per_micron"]
        )
    if type(dbu) is not int or dbu <= 0:
        raise ValueError(f"Invalid design_dbu in {database}")
    return dbu


def invalidate(step) -> None:
    """Detach old analyses before an attempt; leave immutable files for existing readers."""
    path = display_manifest(step)
    if path is None or not path.is_file():
        return
    with workspace_lock(path.parent / "display"):
        if path != step_geometry(step):
            path.unlink(missing_ok=True)
            return
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        filtered = "".join(
            line
            for line in content.splitlines(keepends=True)
            if not line.lstrip().startswith(("display.", "drc="))
        )
        if filtered != content:
            write_text_atomic(path, filtered)


def begin(step) -> int:
    """Invalidate old bindings and anchor freshness to the output filesystem clock."""
    invalidate(step)
    if display_manifest(step) is None:
        return 0
    directory = Path(step.directory) / "data"
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / f".display-start-{uuid.uuid4().hex}"
    try:
        marker.touch(exist_ok=False)
        return marker.stat().st_mtime_ns
    finally:
        marker.unlink(missing_ok=True)


def publish(step, started_ns: int, *, require_fresh_manifest: bool = False) -> bool:
    """Bind fresh native assets after the tool succeeds and before Replay finalizes."""
    geometry = step_geometry(step)
    manifest = display_manifest(step)
    if geometry is None or manifest is None or not geometry.is_file():
        return False
    if (
        geometry != manifest or require_fresh_manifest
    ) and geometry.stat().st_mtime_ns < started_ns:
        return False
    root = Path(step.directory).resolve()
    candidates = []
    # Native reporters own data/feature; published geometry is deliberately excluded.
    for name in ("data", "feature"):
        directory = root / name
        if directory.is_dir():
            candidates.extend(directory.rglob("*.gdisplay"))
    sources = []
    keys = {}
    fields = {}
    before = manifest.read_bytes() if manifest.is_file() else None
    base = before.decode() if before is not None else ""
    for line in base.splitlines():
        if "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key in fields:
            raise ValueError(f"Duplicate geometry manifest key: {key}")
        fields[key] = value
    for path in sorted(candidates):
        try:
            if path.lstat().st_mtime_ns < started_ns:
                continue
            if path.is_symlink():
                raise ValueError("Geometry display candidate is a symlink")
            source = resolve_within(root, path, message="Replay artifact path escapes its root")
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning("Skipping geometry display candidate %s: %s", path, error)
            continue
        info = metadata(source)
        if not belongs_to_step(step.name, info["kind"]):
            continue
        key = info["key"]
        if key in keys:
            if filecmp.cmp(keys[key], source, shallow=False):
                continue
            raise ValueError(f"Duplicate geometry display dataset: {key}")
        if info.get("coordinate_unit", "dbu") != "dbu":
            raise ValueError(f"Unsupported geometry display coordinates: {key}")
        dbu = info.get("dbu_per_micron")
        if "dbu_per_micron" not in fields:
            if geometry == manifest:
                raise ValueError("Missing dbu_per_micron in geometry manifest")
            fields["dbu_per_micron"] = str(_database_dbu(step, geometry, started_ns))
            base = f"dbu_per_micron={fields['dbu_per_micron']}\n"
        if dbu is not None and dbu != int(fields["dbu_per_micron"]):
            raise ValueError(f"Geometry display unit mismatch: {key}")
        keys[key] = source
        sources.append((source, info))
    if not sources:
        return False
    # A unique directory avoids overwriting mapped bytes in another open viewer.
    if (manifest.parent / "display").is_symlink():
        raise ValueError("Geometry display directory is a symlink")
    with workspace_lock(manifest.parent / "display"):
        _publish_files(manifest, sources, before, base)
    return True


def _publish_files(
    manifest: Path, sources: list[tuple[Path, dict]], before: bytes | None, base: str
) -> None:
    relative = Path("display") / uuid.uuid4().hex
    destination = manifest.parent / relative
    destination.mkdir(parents=True)
    temporary = manifest.with_name(f".{manifest.name}.{uuid.uuid4().hex}.tmp")
    try:
        entries = []
        for index, (source, info) in enumerate(sources):
            filename = f"{index:04}.gdisplay"
            link_or_copy_atomic(source, destination / filename)
            if metadata(destination / filename, validate_index=True) != info:
                raise ValueError(f"Geometry display metadata changed while staging: {source}")
            entries.append(f"display.{index:04}={(relative / filename).as_posix()}\n")
        text = "".join(
            line for line in base.splitlines(keepends=True) if not line.startswith("display.")
        )
        temporary.write_text(text.rstrip("\n") + "\n" + "".join(entries))
        current = manifest.read_bytes() if manifest.is_file() else None
        if current != before:
            raise ValueError("Geometry changed while publishing display data")
        temporary.replace(manifest)
    except BaseException:
        temporary.unlink(missing_ok=True)
        shutil.rmtree(destination)
        raise
    with suppress(OSError, RuntimeError, ValueError):
        referenced = {
            (manifest.parent / line.split("=", 1)[1].strip()).resolve()
            for line in text.splitlines()
            if "=" in line
        }
        for sibling in destination.parent.iterdir():
            if (
                sibling != destination
                and re.fullmatch(r"[0-9a-f]{32}", sibling.name)
                and not sibling.is_symlink()
                and sibling.is_dir()
                and not any(path.is_relative_to(sibling.resolve()) for path in referenced)
            ):
                shutil.rmtree(sibling, ignore_errors=True)
