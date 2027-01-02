"""Attempt identity and atomic publication shared by Replay producers and the flow."""

import json
import math
import os
import tempfile
from pathlib import Path

from chipcompiler.utility.compressed_io import open_text_maybe_gzip
from chipcompiler.utility.file import default_file_mode
from chipcompiler.utility.path import resolve_within
from chipcompiler.utility.workspace_lock import workspace_lock


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"Non-finite JSON number: {value}")
    return number


def read_json(path: Path, *, optional_floats: bool = False):
    """Read strict JSON unless the caller validates values and sanitizes optional fields."""
    with open_text_maybe_gzip(path) as stream:
        if optional_floats:
            return json.load(stream)
        return json.load(stream, parse_float=_finite_float, parse_constant=_finite_float)


def sanitize_floats(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: sanitize_floats(item) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_floats(item) for item in value]
    return value


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=path.name, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fchmod(stream.fileno(), default_file_mode())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def replay_root(step) -> Path | None:
    geometry = getattr(step.output, "geometry", None)
    output = getattr(step.output, "dir", None)
    if geometry:
        return Path(geometry) / "replay"
    if output:
        return Path(output) / "geometry/replay"
    if getattr(step, "directory", None):
        return Path(step.directory) / "output/geometry/replay"
    return None


def read_pointer(root: Path) -> dict:
    path = root / "manifest.json"
    try:
        pointer = read_json(path)
    except FileNotFoundError:
        return {}
    if not isinstance(pointer, dict):
        raise ValueError("Replay pointer must be a JSON object")
    return pointer


def update_pointer(
    root: Path, value: dict, *, expected: str | None = None, allow_missing: bool = False
) -> bool:
    """Only the still-current attempt may complete or fail a recording."""
    with workspace_lock(root):
        if expected is not None:
            current = read_pointer(root)
            if current.get("attempt_id") != expected and not (allow_missing and not current):
                return False
        atomic_json(root / "manifest.json", {"schema": "ecos.replay.v1", **value})
        return True


def within(root: Path, path: Path) -> Path:
    return resolve_within(root, path, message="Replay artifact path escapes its root")


def current_artifact(path: Path, started_ns: int, *, workspace_dir=None) -> Path | None:
    if path.is_symlink():
        raise ValueError("Replay artifact is a symlink")
    if not path.is_file():
        return None
    if workspace_dir is not None:
        path = within(Path(workspace_dir), path)
    if path.stat().st_mtime_ns >= started_ns:
        return path
    if path.suffix == ".gds":
        from chipcompiler.data.artifacts.gds import (
            gds_merge_metadata_path,
            harden_gds_merge_advisory,
        )

        metadata = gds_merge_metadata_path(path)
        if (
            not metadata.is_symlink()
            and metadata.is_file()
            and metadata.stat().st_mtime_ns >= started_ns
            and harden_gds_merge_advisory(path) is None
        ):
            return path
    return None
