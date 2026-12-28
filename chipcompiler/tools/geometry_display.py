"""Publish native display assets as immutable members of the current geometry snapshot."""

import filecmp
import json
import logging
import re
import shutil
import struct
import uuid
import zlib
from contextlib import suppress
from io import BytesIO
from pathlib import Path

from chipcompiler.tools.geometry import manifest_version, parse_manifest, read_headless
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


def _manifest(step) -> Path | None:
    path = getattr(getattr(step, "output", None), "geometry_manifest", None)
    return Path(path) if path else None


def invalidate(step) -> None:
    """Detach old analyses before an attempt; leave immutable files for existing readers."""
    path = _manifest(step)
    if path is None:
        return
    if not path.is_file():
        return
    with workspace_lock(path.parent / "display"):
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
    if _manifest(step) is None:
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
    manifest = _manifest(step)
    if manifest is None:
        return False
    marker = None if manifest.is_file() else read_headless(manifest, step=step.name)
    binding = manifest.with_name("headless.json") if marker else manifest
    if not binding.is_file() or (
        require_fresh_manifest and binding.stat().st_mtime_ns < started_ns
    ):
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
    before = b"" if marker else manifest.read_bytes()
    fields = None if marker else parse_manifest(before.decode())
    if fields is not None:
        manifest_version(fields)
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
        info = metadata(source, validate_index=True)
        if not belongs_to_step(step.name, info["kind"]):
            continue
        key = info["key"]
        if key in keys:
            if filecmp.cmp(keys[key], source, shallow=False):
                continue
            raise ValueError(f"Duplicate geometry display dataset: {key}")
        check_units(info, fields)
        keys[key] = source
        sources.append(source)
    if not sources:
        return False
    if marker:
        destination = manifest.parent.parent / marker["sidecars_dir"] / "display"
        temporary = destination.with_name(f".display-{uuid.uuid4().hex}")
        temporary.mkdir()
        try:
            # Scratch reporters may truncate these names in place on the next attempt.
            for index, source in enumerate(sources):
                shutil.copyfile(source, temporary / f"{index:04}.gdisplay")
            temporary.rename(destination)
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return True
    # A unique directory avoids overwriting mapped bytes in another open viewer.
    if (manifest.parent / "display").is_symlink():
        raise ValueError("Geometry display directory is a symlink")
    with workspace_lock(manifest.parent / "display"):
        _publish_files(manifest, sources, before)
    return True


def check_units(info: dict, fields: dict[str, str] | None) -> None:
    key = info["key"]
    if info.get("coordinate_unit", "dbu") != "dbu":
        raise ValueError(f"Unsupported geometry display coordinates: {key}")
    if fields is None:  # Headless: DBU scale is known only after loading LEF + DEF.
        return
    dbu = info.get("dbu_per_micron")
    if "dbu_per_micron" not in fields:
        raise ValueError("Missing dbu_per_micron in geometry manifest")
    if dbu is not None and dbu != int(fields["dbu_per_micron"]):
        raise ValueError(f"Geometry display unit mismatch: {key}")


def _publish_files(manifest: Path, sources: list[Path], before: bytes) -> None:
    relative = Path("display") / uuid.uuid4().hex
    destination = manifest.parent / relative
    destination.mkdir(parents=True)
    temporary = manifest.with_name(f".{manifest.name}.{uuid.uuid4().hex}.tmp")
    try:
        entries = []
        for index, source in enumerate(sources):
            filename = f"{index:04}.gdisplay"
            link_or_copy_atomic(source, destination / filename)
            metadata(destination / filename, validate_index=True)
            entries.append(f"display.{index:04}={(relative / filename).as_posix()}\n")
        text = "".join(
            line
            for line in before.decode().splitlines(keepends=True)
            if not line.startswith("display.")
        )
        temporary.write_text(text.rstrip("\n") + "\n" + "".join(entries))
        if manifest.read_bytes() != before:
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
