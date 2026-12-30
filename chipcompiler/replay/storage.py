"""Attempt identity and atomic publication shared by Replay producers and the flow."""

import json
import math
import mmap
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


SampleIdentity = tuple[int, int, str, str, str, str | None]


def sample_identity(sample: dict) -> SampleIdentity:
    """Validate the fields used to order and interpret a capture before time normalization."""
    if (
        not isinstance(sample, dict)
        or type(sample.get("sequence")) is not int
        or type(sample.get("elapsed_ns")) is not int
        or any(not isinstance(sample.get(k), str) for k in ("phase", "subflow", "state_domain"))
        or (sample.get("scope") is not None and not isinstance(sample["scope"], str))
    ):
        raise ValueError("Invalid Replay sample")
    return (
        sample["sequence"],
        sample["elapsed_ns"],
        sample["phase"],
        sample["subflow"],
        sample["state_domain"],
        sample.get("scope"),
    )


_HEADER_LIMIT = 256 * 1024


def read_native_sample_header(path: Path) -> tuple[dict, bool] | None:
    """Recognize compact, sorted nlohmann samples. The full parse remains authoritative."""
    if not path.name.startswith("ecc-tools-") or path.suffix != ".json":
        return None
    try:
        with (
            path.open("rb") as stream,
            mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data,
        ):
            prefix = b'{"elapsed_ns":'
            if data[: len(prefix)] != prefix or data[-1:] != b"}":
                return None  # Includes gzip under a .json filename.
            token = b',"objects":{'
            start = data.find(token, 0, 64 * 1024)
            if start < 0:
                return None
            start += len(token)
            end = data.rfind(b'},"phase":"', start)
            if end < start:
                return None
            first = start
            while first < end and data[first] in b" \r\n\t":
                first += 1
            has_objects = first != end
            if has_objects and data[first] != ord('"'):
                return None
            # Only elide the producer's array of string keys immediately before scope.
            token = b',"remove":['
            remove = data.find(token, end, end + _HEADER_LIMIT)
            if remove >= 0:
                remove += len(token)
                scope = data.rfind(b'],"scope":"', remove)
                # A second array could otherwise swallow metadata. A ']' inside
                # a bus name, on the other hand, is followed by a closing quote.
                if scope < 0 or data.find(b"],", remove, scope) >= 0:
                    return None
                if start + remove - end + len(data) - scope > _HEADER_LIMIT:
                    return None
                raw = data[:start] + data[end:remove] + data[scope:]
            else:
                if start + len(data) - end > _HEADER_LIMIT:
                    return None
                raw = data[:start] + data[end:]
        header = json.loads(raw)
        sample_identity(header)
        if (
            list(header) != sorted(header)
            or header.pop("objects", None) != {}
            or ((remove >= 0) != ("remove" in header))
            or header.pop("remove", []) != []
            or not isinstance(header.get("producer"), str)
            or not header["producer"].startswith("ecc-tools-")
        ):
            return None
        return header, has_objects
    except (OSError, ValueError, RecursionError):
        return None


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
