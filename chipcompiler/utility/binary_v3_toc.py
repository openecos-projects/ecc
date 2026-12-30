"""Inspect the Binary v3 header and chunk directory without reading payloads."""

import os
import struct
from dataclasses import dataclass
from pathlib import Path

BUNDLE_DOMAIN = 4
PACK_DRC_POD = 0x000E
PACK_CLOCK_TREE_POD = 0x000F
_HEADER = struct.Struct("<8sH2xHH32xQI4x")
_ENTRY = struct.Struct("<IHHBxH4xQQQ")
# Private archive revisions required by BinaryV3Archive::load.
# Library, global, floorplan, instances, netlist, net geometry and tech rules.
_CORE_REVISIONS = {5: 1, 6: 1, 7: 3, 8: 1, 9: 2, 11: 2, 0x1001: 1}
# Minimum schema-major-1 record sizes for the POD chunks in BinaryV3Schema.h.
_POD_STRIDES = dict(
    enumerate((16, 48, 24, 24, 64, 208, 80, 48, 16, 88, 56, 40, 112, 40, 96), start=1)
)


@dataclass(frozen=True, slots=True)
class ChunkTocEntry:
    schema: int
    codec: int
    offset: int
    stored_bytes: int
    raw_bytes: int
    minor: int


@dataclass(frozen=True)
class BinaryV3Toc:
    domain: int
    chunks: dict[int, ChunkTocEntry]

    def has_chunk(self, kind: int) -> bool:
        entry = self.chunks.get(kind)
        return (
            entry is not None
            and entry.schema == 1
            # Empty designs can have zero layers and zero library sites.
            and (kind in (2, 4) or (entry.stored_bytes > 0 and entry.raw_bytes > 0))
            and entry.minor == _CORE_REVISIONS.get(kind, 0)
        )


def inspect_binary_v3(path: Path) -> BinaryV3Toc:
    with path.open("rb", buffering=0) as stream:
        header = stream.read(_HEADER.size)
        if len(header) != _HEADER.size:
            raise ValueError("Truncated Binary v3 header")
        magic, major, domain, flags, toc, count = _HEADER.unpack(header)
        if magic != b"ECCDB\x03\x00\x00" or major != 3 or not 1 <= domain <= BUNDLE_DOMAIN:
            raise ValueError("Invalid Binary v3 magic, format major or domain")
        if (
            toc < _HEADER.size
            or toc % 8
            or toc + count * _ENTRY.size != os.fstat(stream.fileno()).st_size
        ):
            raise ValueError("Invalid Binary v3 TOC alignment or length")
        stream.seek(toc)
        chunks: dict[int, ChunkTocEntry] = {}
        end = _HEADER.size
        for _ in range(count):
            entry = stream.read(_ENTRY.size)
            if len(entry) != _ENTRY.size:
                raise ValueError("Truncated Binary v3 TOC entry")
            kind, schema, minor, codec, stride, offset, stored, raw = _ENTRY.unpack(entry)
            if kind in chunks or offset % 8 or offset < end or offset + stored > toc:
                raise ValueError("Invalid Binary v3 chunk type, alignment, overlap or length")
            if codec > 2 or (flags & 2 and codec != 0) or (codec == 0 and stored != raw):
                raise ValueError("Invalid Binary v3 chunk codec or raw length")
            if schema == 1 and kind in _POD_STRIDES and (stride < _POD_STRIDES[kind] or stride % 8):
                raise ValueError(f"Invalid Binary v3 chunk {kind:#x} record stride")
            chunks[kind] = ChunkTocEntry(schema, codec, offset, stored, raw, minor)
            end = offset + stored
    return BinaryV3Toc(domain, chunks)


CHUNK_DRC_DATA = PACK_DRC_POD
CHUNK_CLOCK_TREE = PACK_CLOCK_TREE_POD
read_toc = inspect_binary_v3


def has_chunk(path: Path, kind: int) -> bool:
    return inspect_binary_v3(path).has_chunk(kind)


def is_binary_v3_edb(path: Path) -> bool:
    try:
        return path.suffix == ".edb" and inspect_binary_v3(path).domain == BUNDLE_DOMAIN
    except (OSError, ValueError):
        return False
