"""Read native DRC arrays and LVS violation lists without loading the full document.

The workspace reader bounds the compressed input. Bound decompressed bytes, row
size and count separately. A parse error or failed gzip CRC discards *all* rows.
"""

import codecs
import gzip
import io
import json
import re
import zlib
from collections.abc import Iterator

from chipcompiler.analysis.quality.evidence.geometry import Marker, marker
from chipcompiler.analysis.quality.files import MIB

MAX_MARKERS = 1 << 17
_MAX_INFLATED = 64 * MIB
_CHUNK = 64 * 1024
_MAX_VALUE = 4 * _CHUNK
_MAX_METADATA_KEYS = 64
_SUMMARY_FIELDS = {
    "schema_version",
    "violation_count",
    "violations_complete",
    "truncated",
    "violations_truncated",
    "is_truncated",
    "sampled",
}
_SPACE = re.compile(r"[ \t\r\n]*")
_DECODER = json.JSONDecoder(parse_constant=lambda _: None)


class _Cursor:
    """Frame one value at a time. All actual JSON decoding stays in the standard library."""

    def __init__(self, stream: io.BytesIO | gzip.GzipFile):
        self.stream = stream
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.text = ""
        self.pos = 0
        self.finished = False

    def _fill(self) -> None:
        chunk = self.stream.read(_CHUNK)
        if self.stream.tell() > _MAX_INFLATED:
            raise ValueError("Oversized detail report")
        self.finished = not chunk
        self.text = self.text[self.pos :] + self.decoder.decode(chunk, final=self.finished)
        self.pos = 0

    def peek(self) -> str:
        while True:
            space = _SPACE.match(self.text, self.pos)
            if space:
                self.pos = space.end()
            if self.pos < len(self.text) or self.finished:
                return self.text[self.pos : self.pos + 1]
            self._fill()

    def _require(self, token: str) -> None:
        if self.peek() != token:
            raise ValueError("Unexpected detail delimiter")
        self.pos += 1

    def value(self) -> object:
        self.peek()
        while True:
            try:
                item, end = _DECODER.raw_decode(self.text, self.pos)
            except json.JSONDecodeError:
                if self.finished:
                    raise
            else:
                if end - self.pos > _MAX_VALUE:
                    raise ValueError("Oversized detail item")
                # A scalar number can straddle the end of a chunk.
                if self.finished or (end < len(self.text) and self.text[end] in ":,]} \r\n\t"):
                    self.pos = end
                    return item
            if len(self.text) - self.pos >= _MAX_VALUE:
                raise ValueError("Oversized detail item")
            self._fill()

    def sequence(self, start: str, end: str) -> Iterator[None]:
        self._require(start)
        if self.peek() != end:
            while True:
                yield
                if self.peek() == end:
                    break
                self._require(",")
        self.pos += 1

    def read(self, *, drc: bool, names: dict[str, str]) -> dict:
        def markers() -> list[Marker | None]:
            result: list[Marker | None] = []
            for _ in self.sequence("[", "]"):
                if len(result) >= MAX_MARKERS:
                    raise ValueError("Too many detail rows")
                result.append(marker(self.value(), drc=drc, names=names))
            return result

        data: dict = {}
        if drc:
            data["violations"] = markers()
        else:
            for _ in self.sequence("{", "}"):
                key = self.value()
                if not isinstance(key, str) or key in data or len(data) >= _MAX_METADATA_KEYS:
                    raise ValueError("Invalid LVS metadata")
                self._require(":")
                if key == "violations":
                    data[key] = markers()
                else:
                    value = self.value()
                    data[key] = value if key in _SUMMARY_FIELDS else None
        if self.peek() or "violations" not in data:
            raise ValueError("Invalid detail document")
        return data


def decode(data: bytes, *, compressed: bool, drc: bool, names: dict[str, str]) -> dict:
    stream = io.BytesIO(data)
    binary = gzip.GzipFile(fileobj=stream, mode="rb") if compressed else stream
    try:
        with binary:
            return _Cursor(binary).read(drc=drc, names=names)
    except (ValueError, OSError, EOFError, RecursionError, zlib.error):
        return {}
