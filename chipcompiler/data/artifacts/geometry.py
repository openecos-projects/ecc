"""Read the bounded metadata section of a native geometry display."""

import json
import struct
import zlib
from io import BytesIO
from pathlib import Path

HEADER = struct.Struct("<8sIIIIQQ")
MAX_METADATA = 1024 * 1024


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
