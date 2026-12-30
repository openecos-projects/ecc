"""Publish native display assets as immutable members of the current geometry snapshot."""

import filecmp
import logging
import re
import shutil
import uuid
from contextlib import suppress
from pathlib import Path

from chipcompiler.data.artifacts.geometry import HEADER as HEADER
from chipcompiler.data.artifacts.geometry import MAX_METADATA as MAX_METADATA
from chipcompiler.data.artifacts.geometry import belongs_to_step, metadata
from chipcompiler.tools.geometry import manifest_version, parse_manifest, read_headless
from chipcompiler.utility.binary_v3_toc import is_binary_v3_edb
from chipcompiler.utility.compressed_io import link_or_copy_atomic
from chipcompiler.utility.file import write_text_atomic
from chipcompiler.utility.json import json_read
from chipcompiler.utility.path import resolve_within
from chipcompiler.utility.workspace_lock import workspace_lock

logger = logging.getLogger(__name__)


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
    if not is_binary_v3_edb(database):
        raise ValueError(f"Invalid EccDB design bundle: {database}")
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
    if geometry is None or manifest is None:
        return False
    bundle = geometry != manifest
    marker = None if bundle or manifest.is_file() else read_headless(manifest, step=step.name)
    binding = manifest.with_name("headless.json") if marker else geometry
    if not binding.is_file() or (
        (bundle or require_fresh_manifest) and binding.stat().st_mtime_ns < started_ns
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
    before = manifest.read_bytes() if manifest.is_file() else None
    base = before.decode() if before is not None else ""
    fields = None if marker else parse_manifest(base)
    if fields is not None and not bundle:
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
        if bundle and not sources:
            fields = {"dbu_per_micron": str(_database_dbu(step, geometry, started_ns))}
            base = f"dbu_per_micron={fields['dbu_per_micron']}\n"
        check_units(info, fields)
        keys[key] = source
        sources.append((source, info))
    if not sources:
        return False
    if marker:
        destination = manifest.parent.parent / marker["sidecars_dir"] / "display"
        temporary = destination.with_name(f".display-{uuid.uuid4().hex}")
        temporary.mkdir()
        try:
            # Scratch reporters may truncate these names in place on the next attempt.
            for index, (source, _) in enumerate(sources):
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
        _publish_files(manifest, sources, before, base)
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
