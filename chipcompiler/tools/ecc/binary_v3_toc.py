"""Inspect Binary v3 metadata and verify stored payloads without decoding them."""

import ctypes
import os
import struct
import zlib
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path

BUNDLE_DOMAIN = 4
_HEADER = struct.Struct("<8sH2xHHQQ16xQII")
_ENTRY = struct.Struct("<IH2xBxHIQQQ")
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
    crc32: int


@dataclass(frozen=True)
class BinaryV3Toc:
    domain: int
    chunks: dict[int, ChunkTocEntry]


def inspect_binary_v3(path: Path) -> BinaryV3Toc:
    with path.open("rb", buffering=0) as stream:
        header = stream.read(_HEADER.size)
        if len(header) != _HEADER.size:
            raise ValueError("Truncated Binary v3 header")
        magic, major, domain, flags, _, _, toc, count, crc = _HEADER.unpack(header)
        if magic != b"ECCDB\x03\x00\x00" or major != 3 or not 1 <= domain <= BUNDLE_DOMAIN:
            raise ValueError("Invalid Binary v3 magic, format major or domain")
        if zlib.crc32(header[:-4]) != crc:
            raise ValueError("Binary v3 header CRC mismatch")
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
            kind, schema, codec, stride, crc, offset, stored, raw = _ENTRY.unpack(entry)
            if kind in chunks or offset % 8 or offset < end or offset + stored > toc:
                raise ValueError("Invalid Binary v3 chunk type, alignment, overlap or length")
            if codec > 2 or (flags & 2 and codec != 0) or (codec == 0 and stored != raw):
                raise ValueError("Invalid Binary v3 chunk codec or raw length")
            if schema == 1 and kind in _POD_STRIDES and (stride < _POD_STRIDES[kind] or stride % 8):
                raise ValueError(f"Invalid Binary v3 chunk {kind:#x} record stride")
            chunks[kind] = ChunkTocEntry(schema, codec, offset, stored, raw, crc)
            end = offset + stored
    return BinaryV3Toc(domain, chunks)


class _XXH128Hash(ctypes.Structure):
    _fields_ = [("low64", ctypes.c_uint64), ("high64", ctypes.c_uint64)]


def _xxhash_library() -> ctypes.CDLL:
    candidates = ["libxxhash.so.0"]
    spec = find_spec("ecc_tools_bin")
    if spec is not None and spec.origin is not None:
        package = Path(spec.origin).parent
        candidates.append(str(package / "lib" / "libxxhash.so.0"))
        candidates.extend(str(path) for path in package.with_suffix(".libs").glob("libxxhash*.so*"))

    for candidate in candidates:
        try:
            lib = ctypes.CDLL(candidate)
            lib.XXH3_createState.argtypes = ()
            lib.XXH3_createState.restype = ctypes.c_void_p
            lib.XXH3_freeState.argtypes = (ctypes.c_void_p,)
            lib.XXH3_freeState.restype = ctypes.c_int
            lib.XXH3_128bits_reset.argtypes = (ctypes.c_void_p,)
            lib.XXH3_128bits_reset.restype = ctypes.c_int
            lib.XXH3_128bits_update.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t)
            lib.XXH3_128bits_update.restype = ctypes.c_int
            lib.XXH3_128bits_digest.argtypes = (ctypes.c_void_p,)
            lib.XXH3_128bits_digest.restype = _XXH128Hash
        except (OSError, AttributeError):
            continue
        return lib
    raise ValueError("Binary v3 XXH3-128 verification is unavailable")


def verify_binary_v3(path: Path, toc: BinaryV3Toc) -> None:
    """Verify chunk CRCs and the writer's XXH3-128 fingerprint without decoding."""
    lib = _xxhash_library()
    state = lib.XXH3_createState()
    if not state:
        raise ValueError("Cannot allocate Binary v3 fingerprint state")
    try:
        if lib.XXH3_128bits_reset(state):
            raise ValueError("Cannot initialize Binary v3 fingerprint")
        with path.open("rb") as stream:
            _, _, _, _, low, high, toc_offset, count, _ = _HEADER.unpack(stream.read(_HEADER.size))
            for kind, entry in toc.chunks.items():
                stream.seek(entry.offset)
                remaining = entry.stored_bytes
                crc = 0
                while remaining:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise ValueError(f"Truncated Binary v3 chunk {kind:#x}")
                    if lib.XXH3_128bits_update(state, block, len(block)):
                        raise ValueError("Cannot update Binary v3 fingerprint")
                    crc = zlib.crc32(block, crc)
                    remaining -= len(block)
                if crc != entry.crc32:
                    raise ValueError(f"Binary v3 chunk {kind:#x} CRC mismatch")

            stream.seek(toc_offset)
            toc_size = count * _ENTRY.size
            raw_toc = stream.read(toc_size)
            if len(raw_toc) != toc_size or lib.XXH3_128bits_update(state, raw_toc, toc_size):
                raise ValueError("Cannot hash Binary v3 TOC")
            digest: _XXH128Hash = lib.XXH3_128bits_digest(state)
            if (digest.low64, digest.high64) != (low, high):
                raise ValueError("Binary v3 content fingerprint mismatch")
    finally:
        lib.XXH3_freeState(state)
