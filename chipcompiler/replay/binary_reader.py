"""Reference ERB1 reader for producer round-trip checks."""

import json
import struct

from .binary.format import FULL_KEYS, GRID_FIELDS, GRID_FORMAT, NET, bounded, state_sections
from .grids import canonical_shape_key, grid_object


class Reader:
    def __init__(self, data):
        self.data = memoryview(data)
        self.pos = 0
        self.strings = []

    def raw(self, n):
        end = self.pos + n
        if end > len(self.data):
            raise ValueError("Truncated ERB1")
        data = self.data[self.pos : end]
        self.pos = end
        return data

    def read(self, fmt):
        fields = struct.Struct("<" + fmt)
        return fields.unpack(self.raw(fields.size))

    def number(self, fmt="I"):
        return self.read(fmt)[0]

    def column(self, fmt, count):
        return self.read(f"{count}{fmt}")

    def mode(self, maximum):
        return bounded(self.number("B"), maximum)

    def string(self):
        return self.strings[self.number()]

    def compact_key(self):
        tag = self.number("B")
        if tag == 0:
            return self.string()
        if tag == 1:
            return f"g:{self.string()}:{self.number('Q'):016x}:{self.number()}"
        raise ValueError("Invalid compact key")

    def keys(self, kind, n):
        def item(tag):
            if tag == 0:
                return self.string()
            if tag == 1:
                return f"g:{kind}:{self.number('Q'):016x}:{self.number()}"
            if tag in (2, 3, 4):
                return tag
            raise ValueError("Invalid key mode")

        mode = self.number("B")
        if mode == 1:
            hashes = self.column("Q", n)
            ordinals = self.column("I", n) if self.mode(1) else [0] * n
            return [f"g:{kind}:{h:016x}:{o}" for h, o in zip(hashes, ordinals, strict=True)]
        return [item(self.number("B") if mode == 5 else mode) for _ in range(n)]

    def chunk(self, upsert):
        kind = self.string()
        n, wide = self.read("IH")
        if not 0 < n <= 65536 or wide > 1:
            raise ValueError("Invalid chunk header")
        keys = self.keys(kind, n)
        objects = [{"kind": kind} for _ in range(n)]
        for field in ("name", "layer", "master"):
            mode = self.mode(2)
            indices = self.column("I", n) if mode == 2 else [self.number() if mode else 0] * n
            for obj, idx in zip(objects, indices, strict=True):
                if idx:
                    obj[field] = self.strings[idx]
        if self.mode(1):
            tags = self.column("B", n)
            bounded(max(tags), 2)
            for t, fmt in [(1, "q"), (2, "I")]:
                for obj, tag in zip(objects, tags, strict=True):
                    if t == tag:
                        value = self.number(fmt)
                        obj["orient"] = self.strings[value] if t == 2 else value
        x, y = self.read("qq")
        cols = [self.column("q" if wide else "i", n) for _ in range(4)]
        for obj, (dx, dy, w, h) in zip(objects, zip(*cols, strict=True), strict=True):
            x += dx
            y += dy
            if w < 0 or h < 0 or min(x, y) < -(2**63) or max(x + w, y + h) >= 2**63:
                raise ValueError("Invalid ERB1 bbox")
            obj["bbox"] = [x, y, x + w, y + h]
        mode = self.number("B")
        for obj, tag in zip(objects, self.column("B", n) if mode == 4 else [mode] * n, strict=True):
            if tag:
                obj["net_kind"] = self.string() if tag == 4 else NET[tag]
        mode = self.number("B")
        for obj, tag in zip(objects, self.column("B", n) if mode == 3 else [mode] * n, strict=True):
            if tag:
                obj["placed"] = tag == 1
        if self.mode(1):
            count = bounded(self.number(), n)
            for i, bx, by, ex, ey, width in zip(
                *(self.column(fmt, count) for fmt in "Iqqqqq"), strict=True
            ):
                objects[i]["segment"] = {"begin": [bx, by], "end": [ex, ey], "width": width}
        for field in ("pins", "extra"):
            length = self.number("Q")
            if length:
                end = self.pos + length
                for _ in range(self.number()):
                    i, size = self.read("II")
                    value = json.loads(bytes(self.raw(size)))
                    if field == "extra":
                        objects[i].update(value)
                    else:
                        objects[i][field] = value
                if self.pos != end:
                    raise ValueError("Invalid ERB1 block length")
        for key, obj in zip(keys, objects, strict=True):
            if key in (2, 3):
                key = ("inst:" if key == 2 else "halo:") + obj.get("name", "")
            elif key == 4:
                key = kind
            upsert[key] = obj


def decode(data):
    r = Reader(data)
    magic, version, flags, sequence, revision, base, total, count = r.read("4sHHIqIII")
    if magic != b"ERB1" or version != 1 or flags & ~7 or not 0 < count <= 8_000_000:
        raise ValueError("Invalid ERB1 header")
    bounded(total, 16_000_000)
    r.strings = [bytes(r.raw(bounded(r.number(), 64 << 20))).decode() for _ in range(count)]
    if r.strings[0] != "":
        raise ValueError("Invalid ERB1 string sentinel")
    upsert = {}
    for _ in range(bounded(r.number(), 1_000_000)):
        kind, layer, name, *fields = r.read(GRID_FORMAT)
        g = dict(
            zip(GRID_FIELDS, fields, strict=True),
            kind=r.strings[kind],
            layer=r.strings[layer] if layer else None,
            name=r.strings[name] if name else None,
        )
        if not (
            0 < g["count"] <= min(10_000_000, total - len(upsert))
            and g["pitch"] > 0
            and g["axis"] <= 1
            and g["has_segment"] <= 1
            and g["span_lo"] <= g["span_hi"]
            and g["bbox_pad"] >= 0
            and g["width"] >= 0
        ):
            raise ValueError("Invalid ERB1 grid")
        for i in range(g["count"]):
            obj = grid_object(g, g["origin"] + i * g["pitch"])
            upsert[canonical_shape_key(obj)] = obj
    for _ in range(bounded(r.number(), total - len(upsert))):
        r.chunk(upsert)
    if len(upsert) != total:
        raise ValueError("ERB1 object count mismatch")
    result = dict(
        sequence=sequence,
        base_revision=revision,
        checkpoint=bool(flags & 1),
        base_checkpoint=base if flags & 2 else None,
        upsert=upsert,
    )
    result["remove"] = [r.compact_key() for _ in range(r.number())]
    result["translate"] = {r.compact_key(): list(r.read("qq")) for _ in range(r.number())}
    incremental = bool(flags & 4)
    if incremental:
        result["incremental_state"] = True
    for fields, deleted in state_sections(result["checkpoint"], incremental):
        for field in fields:
            values = [r.compact_key() for _ in range(r.number())]
            if fields == FULL_KEYS or values:
                result[field] = values
        value = json.loads(bytes(r.raw(r.number("Q"))) or b"{}")
        if fields == FULL_KEYS or value:
            result[deleted] = value
    if r.pos != len(data):
        raise ValueError("Trailing ERB1 data")
    return result
