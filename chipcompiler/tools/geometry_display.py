"""Publish native display assets as immutable members of the current geometry snapshot."""

import filecmp
import logging
import re
import shutil
import uuid
import zlib
from contextlib import suppress
from pathlib import Path

from chipcompiler.data.artifacts.geometry import HEADER as HEADER
from chipcompiler.data.artifacts.geometry import MAX_METADATA as MAX_METADATA
from chipcompiler.data.artifacts.geometry import belongs_to_step, metadata
from chipcompiler.tools.geometry import manifest_version, parse_manifest, read_headless
from chipcompiler.utility.compressed_io import link_or_copy_atomic
from chipcompiler.utility.file import write_bytes_atomic, write_text_atomic
from chipcompiler.utility.path import resolve_within
from chipcompiler.utility.workspace_lock import workspace_lock

logger = logging.getLogger(__name__)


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


def transcode_records_zlib(source: Path, target: Path) -> bool:
    """Compress validated RECORDS and their offset table only if it saves space."""
    with source.open("rb") as stream:
        header = stream.read(HEADER.size)
        if len(header) != HEADER.size:
            return False
        magic, version, encoding, size, record_size, count, index = HEADER.unpack(header)
        if (magic, version, encoding, record_size) != (b"ECOSDSP1", 1, 2, 0):
            return False
        catalog = stream.read(size)
        body = stream.read()
    compressed = zlib.compress(body, level=1)
    if len(compressed) >= len(body):
        return False
    # Encoding 3 addresses the index relative to the decoded body, not the file.
    decoded_index = index - HEADER.size - size
    header = HEADER.pack(magic, version, 3, size, 0, count, decoded_index)
    write_bytes_atomic(target, header + catalog + compressed)
    return True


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
                target = temporary / f"{index:04}.gdisplay"
                if not transcode_records_zlib(source, target):
                    shutil.copyfile(source, target)
                metadata(target, validate_index=True)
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
            target = destination / filename
            if not transcode_records_zlib(source, target):
                link_or_copy_atomic(source, target)
            metadata(target, validate_index=True)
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
