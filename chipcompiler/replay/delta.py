"""Compact v2 translations preserve exact geometry and pin positions."""

import contextlib
import math
import os
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

_MOVABLE_KINDS = {"instance", "macro"}


def translations(previous, upsert):
    remaining, moved = {}, {}
    for key, current in upsert.items():
        if current["kind"] not in _MOVABLE_KINDS:
            remaining[key] = current
            continue
        old = previous.get(key)
        offset = translation(old, current)
        if offset is None:
            remaining[key] = current
        else:
            moved[key] = offset
    return remaining, moved


def translation_offset(old, new):
    if old.get("orient") != new.get("orient"):
        return None
    a, b = old["bbox"], new["bbox"]
    dx, dy = b[0] - a[0], b[1] - a[1]
    if b[2:] != [a[2] + dx, a[3] + dy]:
        return None
    return [dx, dy]


def translated_pins(pins, dx, dy):
    translated = {}
    for name, pin in pins.items():
        position = pin.get("position") if isinstance(pin, dict) else None
        if isinstance(position, list) and len(position) == 2:
            translated[name] = {**pin, "position": [position[0] + dx, position[1] + dy]}
    return translated


def translation(old, new):
    if not old or old["kind"] not in _MOVABLE_KINDS:
        return None
    offset = translation_offset(old, new)
    if offset is None:
        return None
    if {k: v for k, v in old.items() if k not in {"bbox", "pins"}} != {
        k: v for k, v in new.items() if k not in {"bbox", "pins"}
    }:
        return None
    old_pins, new_pins = old.get("pins", {}), new.get("pins", {})
    if old_pins.keys() != new_pins.keys():
        return None
    if translated_pins(old_pins, *offset) != new_pins:
        return None
    return offset


BINARY_MIN_OBJECTS = 10_000


def write_frame(directory, relative, payload):
    relative, encoding, _ = write_frame_with_size(directory, relative, payload)
    return relative, encoding


def write_frame_with_size(directory, relative, payload):
    """Compression is explicit in the v2 index; small debug frames stay plain JSON."""
    import gzip
    import json
    import tempfile

    from .binary_frame import BinaryLimit, encode_binary_delta

    binary = None
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("upsert"), dict)
        and "sequence" in payload
        # The binary wire format cannot represent scope replacement.
        and "replace_scope" not in payload
        and len(payload["upsert"]) + len(payload.get("remove", ()))
        >= int(os.getenv("ECC_REPLAY_BINARY_MIN_OBJECTS", BINARY_MIN_OBJECTS))
    ):
        with contextlib.suppress(BinaryLimit):
            binary = encode_binary_delta(payload)
    if binary is not None:
        size = len(binary)
        data = gzip.compress(binary, compresslevel=1, mtime=0)
        relative = relative.removesuffix(".json") + ".bin.gz"
        encoding = "gzip+bin"
    else:
        data = json.dumps(
            payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
        size = len(data)
        encoding = "json"
        if len(data) >= 1024 * 1024:
            data = gzip.compress(data, compresslevel=1, mtime=0)
            relative += ".gz"
            encoding = "gzip+json"
    if payload.get("base_checkpoint") is not None:
        # Older v2 readers reject the explicit encoding instead of silently
        # treating this compact checkpoint as the complete physical scene.
        encoding += "+base"
    from chipcompiler.utility.file import default_file_mode

    path = directory / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), default_file_mode())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return relative, encoding, size


FIXED_GROUPS = {
    "die": (0, "Die boundary"),
    "core": (1, "Core boundary"),
    "row": (2, "Placement rows"),
    "track_grid": (3, "Routing tracks"),
    "pin": (4, "IO pins"),
    "halo": (5, "Macro halos"),
}


@lru_cache(maxsize=256)
def _numeric_layer(layer: str) -> int:
    suffix = re.search(r"([0-9]+)\Z", layer)
    return min(int(suffix[1]), 2**32 - 1) if suffix else 2**32 - 1


def reveal_group(obj):
    kind, layer = obj["kind"], obj.get("layer", "")
    if kind in {"route_congestion", "route_violation", "route_region"}:
        return None
    if kind in FIXED_GROUPS:
        rank, name = FIXED_GROUPS[kind]
        return rank, 0, name
    if kind in _MOVABLE_KINDS:
        return 6, 0, f"Cells · {obj.get('master', '')}"
    numeric_layer = _numeric_layer(layer) if kind in {"pdn", "wire", "via"} else 0
    rank = 7 if kind in {"pdn", "wire", "via", "route"} else 8
    name = f"PDN · {layer or 'connections'}" if kind == "pdn" else f"{kind} · {layer}"
    return rank, numeric_layer, name


def classify_clip(previous, frame, objects, upsert, removed):
    """Match chip-viewer's clip plan using the semantic diff before encoding it."""
    if previous is None and frame["state_domain"] == "native_input":
        return "hold", 0.35
    if frame.get("geometry_ref") == "final":
        # Endpoint-only recordings still need a playable process clip.
        if previous is None or previous["state_domain"] == "native_input":
            return "reveal", 0.5
        return "hold", 0.0
    boundary = previous is None or any(previous[k] != frame[k] for k in ("phase", "subflow"))
    motion_domain = (
        frame.get("phase") == "pre_optimizer_step"
        and previous is not None
        and previous["state_domain"] == frame["state_domain"] == "algorithm_state"
    ) or (
        frame.get("phase") == "global_placement"
        and previous is not None
        and previous["state_domain"] == frame["state_domain"] == "gp_iteration"
    )
    motion = not removed and not boundary and motion_domain
    largest_move = 0.0
    groups = Counter()
    group_cache = {}
    for key, obj in upsert.items():
        if motion:
            old = objects.get(key)
            offset = translation_offset(old, obj) if old else None
            motion = (
                offset is not None
                and old is not None
                and obj["kind"] in _MOVABLE_KINDS
                and old["kind"] == obj["kind"]
                and all(old.get(k, "") == obj.get(k, "") for k in ("master", "layer"))
            )
            if offset is not None:
                largest_move = max(largest_move, math.hypot(*offset))
        fields = obj["kind"], obj.get("layer", ""), obj.get("master", "")
        if fields not in group_cache:
            group_cache[fields] = reveal_group(obj)
        group = group_cache[fields]
        if group is not None:
            groups[group] += 1
    if groups or removed:
        if motion:
            box = objects.get("die", {}).get("bbox", [0, 0, 0, 0])
            extent = max(1.0, math.hypot(box[2] - box[0], box[3] - box[1]))
            return "motion", min(1.2, 0.3 + math.sqrt(largest_move / extent) * 2.0)
        seconds = sum(1.1 if groups[key] > 1 else 0.6 for key in sorted(groups))
        return "reveal", min(6.0, max(0.6, seconds))
    if previous is not None and previous["metrics"] != frame.get("metrics", {}):
        return "hold", 0.5
    return "hold", 0.25 if boundary else 0.0
