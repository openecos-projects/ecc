"""Placement-only PNG preview of a native geometry snapshot.

Read the v1 ShapeRecord and OwnerRef tables, leaving routing and power
available in the original snapshot. Keep the native thumbnail for layouts
without placed instances or snapshots using a different binary format.
"""

import logging
import struct
from io import BytesIO
from pathlib import Path

from chipcompiler.tools.ecc.geometry_reuse import base_files
from chipcompiler.utility.file import write_bytes_atomic

_HEADER = struct.Struct("<QIIHHIQQQQ")
_DIE, _CORE, _INSTANCE = 1, 2, 4  # OwnerType in OwnerRef.h
_ALIVE = 1


def _records(path: Path, kind: int, record_size: int):
    import numpy as np

    with path.open("rb") as stream:
        magic, version, offset, file_kind, _, size, count, *_ = _HEADER.unpack(
            stream.read(_HEADER.size)
        )
    if (magic, version, offset, file_kind, size) != (
        0x454347454F4D3031,
        1,
        _HEADER.size,
        kind,
        record_size,
    ) or path.stat().st_size != offset + count * size:
        raise ValueError("Unsupported geometry record table")
    return np.memmap(path, mode="r", dtype=np.uint8, offset=offset, shape=(count, size))


def _placement(files: dict[str, Path]):
    from itertools import chain

    from PIL import Image, ImageDraw

    # Offsets follow ecc-tools GeometrySnapshotSchema.h, ShapeRecord.h and OwnerRef.h.
    shapes = _records(files["shapes"], 2, 56)
    owners = _records(files["owners"], 4, 40)
    boxes = []
    bounds = {}
    for start in range(0, len(shapes), 262144):
        chunk = shapes[start : start + 262144]
        indices = chunk[:, 20:24].view("<u4").ravel()
        kinds = owners[indices, 0]
        alive = chunk[:, 15] == _ALIVE
        rects = chunk[:, 40:].view("<i4")
        for kind in (_DIE, _CORE):
            matches = rects[alive & (kinds == kind)]
            if len(matches):
                bounds[kind] = matches[0]
        cells = rects[alive & (kinds == _INSTANCE)]
        if len(cells):
            boxes.append(cells)
    if _DIE not in bounds or not boxes:
        return None
    left, bottom, right, top = map(int, bounds[_DIE])
    if right <= left or top <= bottom:
        return None
    scale = 992 / max(right - left, top - bottom)
    image = Image.new("RGB", (1024, 1024), "#101923")
    draw = ImageDraw.Draw(image)

    def pixels(box):
        x1, y1, x2, y2 = box
        return (
            round(512 + (x1 - (left + right) / 2) * scale),
            round(512 + ((top + bottom) / 2 - y2) * scale),
            round(512 + (x2 - (left + right) / 2) * scale),
            round(512 + ((top + bottom) / 2 - y1) * scale),
        )

    draw.rectangle(pixels(bounds[_DIE]), "#1b2c3d", "#c6deea", width=2)
    if _CORE in bounds:
        draw.rectangle(pixels(bounds[_CORE]), "#122130", "#567083")
    for rect in map(pixels, chain.from_iterable(batch.tolist() for batch in boxes)):
        width, height = rect[2] - rect[0], rect[3] - rect[1]
        if min(width, height) >= 10:
            draw.rectangle(rect, "#287f91", "#a9efeb", width=2)
        else:
            draw.rectangle(rect, "#729ccc", "#244363" if min(width, height) >= 3 else None)
    return image


def save_placement_preview(geometry: Path, png: Path) -> None:
    try:
        fields, files = base_files(geometry)
        if fields.get("schema_version", "1") != "1":
            return
        image = _placement(files)
        if image is not None:
            buffer = BytesIO()
            image.save(buffer, format="PNG")
            write_bytes_atomic(png, buffer.getvalue())
    except (ImportError, OSError, ValueError, IndexError, struct.error) as exc:
        logging.getLogger(__name__).warning("Keeping native thumbnail for %s: %s", png, exc)
