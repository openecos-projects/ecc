"""Materialize one committed step without replacing other geometry products."""

import filecmp
import json
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.data.artifacts.names import GEOMETRY_MANIFEST_FILENAME
from chipcompiler.data.flow.document import load_flow_document
from chipcompiler.data.handshake.codec import load_response
from chipcompiler.data.handshake.messages import ResponseStatus
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.storage.workspace import load_workspace
from chipcompiler.tools.ecc.builder import build_step
from chipcompiler.tools.geometry import (
    CLOCK_TREE_FILES,
    check_version,
    declared_def,
    read_headless,
    read_manifest,
    side_files,
    validate_manifest,
)
from chipcompiler.tools.geometry_display import check_units, metadata
from chipcompiler.utility.compressed_io import link_or_copy_atomic
from chipcompiler.utility.workspace_lock import workspace_lock

_NATIVE_CLOCK_TREE_FILES: tuple[tuple[str, str], ...] = tuple(
    (key, f"geometry.clock_tree.{key.removeprefix('clock_tree_')}.bin") for key in CLOCK_TREE_FILES
)
_NATIVE_CLOCK_TREE_SCHEMA_VERSION = "1"


def _resolve(root: Path, name: str) -> Path:
    flow = load_flow_document(root / "home/flow.json")
    row = next((row for row in flow.get("steps", []) if row["name"] == name), None)
    if not row or row["state"] != StateEnum.Success:
        raise ValueError(f"{name} requires a successful step output")
    directory = root / recorded_step_directory(row)
    geometry = directory / "output/geometry"
    if geometry.resolve() != geometry or (geometry / "epochs").is_symlink():
        raise ValueError("Unsafe geometry directory")
    return geometry / GEOMETRY_MANIFEST_FILENAME


@dataclass(frozen=True)
class _Headless:
    attempt: str
    source: Path
    files: dict[str, Path]
    clock: Path | None
    native_clock_tree: dict[str, Path] = field(default_factory=dict)


def _native_clock_tree(geometry: Path, *, required: bool = False) -> dict[str, Path]:
    directory = geometry / "clock_tree"
    if directory.is_symlink():
        raise ValueError("Unsafe native clock tree directory")
    if not directory.exists():
        if required:
            raise ValueError("Missing native clock tree directory")
        return {}
    if not directory.is_dir():
        raise ValueError("Unsafe native clock tree sidecar")
    files: dict[str, Path] = {}
    for key, filename in _NATIVE_CLOCK_TREE_FILES:
        path = directory / filename
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Missing or unsafe native clock tree binary: {filename}")
        files[key] = path
    return files


def _headless(manifest: Path, step: str) -> _Headless | None:
    marker = read_headless(manifest, step=step)
    if not marker:
        return None
    output = manifest.parent.parent
    attempt = marker["attempt_id"]
    response = load_response(output.parent)
    if response and (
        response.attempt_id != attempt
        or response.step != marker["step"]
        or response.status != ResponseStatus.SUCCESS
    ):
        raise ValueError("Headless geometry does not match the published attempt")
    root = output / marker["sidecars_dir"]
    clock = root / "clock_tree_request.json"
    drc = root / "geometry.drc.gdisplay"
    display = root / "display"
    if display.is_symlink() or clock.is_symlink():
        raise ValueError("Missing or unsafe geometry sidecars")
    files = {"drc": drc} if drc.exists() else {}
    for index, path in enumerate(sorted(display.glob("*.gdisplay"))):
        files[f"display.{index:04}"] = path
    if any(path.is_symlink() or not path.is_file() for path in files.values()):
        raise ValueError("Unsafe geometry display sidecar")
    native_ct = _native_clock_tree(
        manifest.parent, required=marker.get("native_clock_tree") is True
    )
    return _Headless(
        attempt,
        output / marker["def"],
        files,
        clock if clock.is_file() else None,
        native_ct,
    )


def _cached(manifest: Path, version: int, sidecars: _Headless | None, *, drc: bool) -> dict | None:
    if not manifest.is_file():
        return None
    try:
        fields = validate_manifest(manifest, require_drc=drc)
        if fields["schema_version"] != str(version):
            return None
        if not sidecars:
            return fields
        if fields.get("headless_attempt_id") != sidecars.attempt:
            return None
        native_ct = sidecars.native_clock_tree
        clock = None if native_ct else sidecars.clock
        if bool(native_ct or clock) != bool(fields.get("clock_tree_meta")):
            return None
        if native_ct:
            if fields.get("clock_tree_schema_version") != _NATIVE_CLOCK_TREE_SCHEMA_VERSION:
                return None
            for key, source in native_ct.items():
                target = manifest.parent / fields[key]
                if not source.samefile(target) and not filecmp.cmp(source, target, shallow=False):
                    return None
        published = manifest.stat().st_mtime_ns
        if any(path.stat().st_mtime_ns > published for path in (sidecars.source, clock) if path):
            return None
        keys = {key for key in fields if key == "drc" or key.startswith("display.")}
        if keys != sidecars.files.keys():
            return None
        for key, source in sidecars.files.items():
            target = manifest.parent / fields[key]
            if not source.samefile(target) and not filecmp.cmp(source, target, shallow=False):
                return None
        return fields
    except (OSError, ValueError):
        return None


def _publish(
    stage: Path,
    manifest: Path,
    version: int,
    sidecars: _Headless | None,
    *,
    drc: bool,
) -> dict:
    temporary = stage / manifest.name
    fields = read_manifest(temporary)
    if fields.get("schema_version") != str(version):
        raise ValueError(f"Expected schema_version={version} in the exported geometry manifest")
    epoch = fields.get("active_epoch", "")
    if not epoch.isascii() or not epoch.isdigit() or int(epoch) <= 0:
        raise ValueError("Invalid geometry epoch")
    relative = Path("epochs") / epoch
    if sidecars:
        fields["headless_attempt_id"] = sidecars.attempt
        if sidecars.native_clock_tree:
            for key, source in sidecars.native_clock_tree.items():
                target = relative / source.name
                link_or_copy_atomic(source, stage / target)
                fields[key] = target.as_posix()
            fields["clock_tree_schema_version"] = _NATIVE_CLOCK_TREE_SCHEMA_VERSION
        elif sidecars.clock and not fields.get("clock_tree_meta"):
            raise ValueError("Missing requested clock tree")
    for key, source in (sidecars.files if sidecars else {}).items():
        info = metadata(source, validate_index=True)
        if key == "drc":
            target = relative / "geometry.drc.gdisplay"
        else:
            check_units(info, fields)
            target = relative / "display" / f"{key.removeprefix('display.')}.gdisplay"
        link_or_copy_atomic(source, stage / target)
        fields[key] = target.as_posix()
    temporary.write_text(
        "".join(f"{key}={value}\n" for key, value in fields.items()), encoding="utf-8"
    )
    validate_manifest(temporary, require_drc=drc)
    if any(not Path(fields[key]).is_relative_to(relative) for key in side_files(fields)):
        raise ValueError("Staged geometry references another epoch")
    destination = manifest.parent / relative
    destination.parent.mkdir(exist_ok=True)
    (stage / relative).rename(destination)
    try:
        temporary.replace(manifest)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return fields


def _worker_request(
    root: Path, output: Path, name: str, version: int, sidecars: _Headless | None
) -> dict:
    workspace = load_workspace(root, read_only=True)
    if workspace is None:
        raise ValueError(f"Cannot open workspace: {root}")
    if sidecars:
        source = sidecars.source
    else:
        step = build_step(workspace, name, None, None, step_directory=output.parent)
        if not step.output.def_:
            raise ValueError("No declared output DEF")
        source = declared_def(output, step.output.def_.relative_to(output).as_posix())
    clock = {}
    if sidecars and sidecars.clock and not sidecars.native_clock_tree:
        clock = json.loads(sidecars.clock.read_text(encoding="utf-8"))
        if (
            not isinstance(clock, dict)
            or clock.get("stage") != name
            or "graph" not in clock
            or (clock["graph"] is not None and not isinstance(clock["graph"], dict))
        ):
            raise ValueError("Invalid clock tree request")
    return {
        "action": "materialize",
        "source": str(source),
        "tech": str(workspace.pdk.tech or ""),
        "lefs": list(map(str, workspace.pdk.lefs)),
        "config": str(workspace.config["db"]),
        "geometry_schema_version": version,
        "clock_stage": clock.get("stage"),
        "clock_graph": clock.get("graph"),
    }


def materialize_step_geometry(
    workspace_dir: Path, step_name: str, *, schema_version: int = 2, force: bool = False
) -> dict:
    started = time.perf_counter()
    check_version(schema_version)
    root = workspace_dir.expanduser().resolve()
    with workspace_lock(root):
        locked = time.perf_counter()
        manifest = _resolve(root, step_name)
        geometry = manifest.parent
        output = geometry.parent
        sidecars = _headless(manifest, step_name)
        if sidecars and sidecars.native_clock_tree and schema_version != 2:
            raise ValueError(
                "Native PlaceOpt clock tree binaries require geometry schema_version=2"
            )
        drc = step_name == StepEnum.DRC.value
        resolved = time.perf_counter()
        fields = None if force else _cached(manifest, schema_version, sidecars, drc=drc)
        checked = time.perf_counter()
        timings = {
            "lock": (locked - started) * 1000,
            "resolve": (resolved - locked) * 1000,
            "cache_check": (checked - resolved) * 1000,
        }
        hit = fields is not None
        if fields is None:
            from chipcompiler.engine.workspace.edit.worker import run_worker

            if drc and (not sidecars or "drc" not in sidecars.files):
                raise ValueError("Cannot reconstruct DRC display from DEF")
            request = _worker_request(root, output, step_name, schema_version, sidecars)
            timings["resolve"] += (time.perf_counter() - checked) * 1000
            stage = geometry / f".materialize-staging-{uuid.uuid4().hex}"
            stage.mkdir(parents=True)
            try:
                timings.update(run_worker(request, stage))
                exported = time.perf_counter()
                fields = _publish(stage, manifest, schema_version, sidecars, drc=drc)
                timings["sidecars"] = (time.perf_counter() - exported) * 1000
            finally:
                shutil.rmtree(stage)
        paths = {geometry / fields[key] for key in side_files(fields)}
        disk_bytes = manifest.stat().st_size + sum(path.stat().st_size for path in paths)
        timings["total"] = (time.perf_counter() - started) * 1000
        return {
            "manifest": str(manifest),
            "cache_hit": hit,
            "schema_version": schema_version,
            "disk_bytes": disk_bytes,
            "timings_ms": timings,
        }
