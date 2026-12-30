"""Keep physical net traversal stable across Sizer handoffs."""

import gzip
import logging
import re
from itertools import pairwise
from pathlib import Path

from chipcompiler.utility.compressed_io import atomic_gzip

logger = logging.getLogger(__name__)


def _physical_name(name: bytes) -> bytes:
    # Brackets inside a scalar name are literal. Only a final bus index
    # remains unescaped in the DEF sort key. Never change the stored name.
    if b"[" not in name and b"]" not in name:
        return name
    bit = re.search(rb"\[-?\d+\]$", name)
    end = bit.start() if bit else len(name)
    return name[:end].replace(b"[", b"\\[").replace(b"]", b"\\]") + name[end:]


def order_sizer_nets(staged: Path) -> None:
    """Normalize Sizer's lexical order before publishing both DEF and EDB.

    Sizer sorts by raw spelling. For example, a literal data[0]_buf can
    precede data[1] and change the order of placement or routing. Only
    handle Sizer's plain, sorted NETS records, never arbitrary input DEF.
    """
    with gzip.open(staged, "rb") as source:
        data = source.read()
    header = re.search(rb"(?m)^NETS (\d+) ;\n", data)
    if not header or b'\nBUSBITCHARS "[]" ;\n' not in data[: header.start()]:
        return
    start = header.end()
    end = data.find(b"\nEND NETS\n", start)
    if end < 0:
        return
    body = data[start : end + 1]
    if any(marker in body for marker in (b'"', b"#", b"\\", b"\r")):
        return

    records = list(re.finditer(rb"(?m)^ +- (\S+) [^;]*;\n", body))
    if len(records) != int(header[1]) or sum(r.end() - r.start() for r in records) != len(body):
        return
    if any(a[1] >= b[1] for a, b in pairwise(records)):
        return
    ordered = sorted(records, key=lambda r: _physical_name(r[1]))
    if ordered == records:
        return
    with atomic_gzip(staged) as output:
        output.write(data[:start])
        for record in ordered:
            output.write(record[0])
        output.write(data[end + 1 :])
    moved = sum(a != b for a, b in zip(records, ordered, strict=True))
    logger.info("Normalized %d of %d Sizer DEF net positions in %s", moved, len(records), staged)
