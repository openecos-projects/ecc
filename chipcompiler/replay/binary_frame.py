"""ERB1 little-endian replay columns. Index zero means an absent optional string.

Tagged orient and net columns store the entire tag array first, then one packed
array per payload type in tag order. Mixed keys instead interleave tag and value.
"""

import json
import re
import struct
from collections import defaultdict

from .grids import extract_regular_grids

GRID_FORMAT = "IIIBBqqqqqqI"
GRID_FIELDS = (
    "axis",
    "has_segment",
    "span_lo",
    "span_hi",
    "width",
    "bbox_pad",
    "origin",
    "pitch",
    "count",
)
FULL_KEYS = ("touched", "restored")
PATCH_KEYS = ("touched_add", "deleted_remove", "restored_add", "restored_remove")
CANONICAL = re.compile(r"g:(.+):([0-9a-f]{16}):(0|[1-9][0-9]{0,9})\Z", re.DOTALL)
NET = (None, "power", "signal", "pin")
COLUMNS = {
    "kind",
    "bbox",
    "name",
    "layer",
    "master",
    "orient",
    "net_kind",
    "placed",
    "segment",
    "pins",
}


def state_sections(checkpoint, incremental):
    if checkpoint or not incremental:
        yield FULL_KEYS, "deleted"
    if incremental:
        yield PATCH_KEYS, "deleted_add"


def compact_json(value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    bounded(len(data), 256 << 20)
    return data


def pack(fmt, *values):
    return struct.pack("<" + fmt, *values)


def column(fmt, values):
    return pack(f"{len(values)}{fmt}", *values)


def canonical(key):
    m = CANONICAL.fullmatch(key)
    if m and (ordinal := int(m[3])) <= 0xFFFFFFFF:
        return m[1], int(m[2], 16), ordinal


class BinaryLimit(ValueError):
    """The frame needs the JSON representation to preserve its contents."""


def bounded(value, maximum):
    if value > maximum:
        raise BinaryLimit(f"ERB1 limit exceeded: {value} > {maximum}")
    return value


class Writer:
    def __init__(self):
        self.body = bytearray()
        # None is the absent string sentinel; explicit "" gets its own index.
        self.strings = {None: 0}

    def index(self, value):
        return self.strings.setdefault(value, len(self.strings))

    def key(self, key):
        parts = canonical(key)
        if parts:
            kind, h, ordinal = parts
            return pack("BIQI", 1, self.index(kind), h, ordinal)
        return pack("BI", 0, self.index(key))

    def key_column(self, kind, items):
        tags, values = [], []
        for key, obj in items:
            name = obj.get("name", "")
            parts = canonical(key)
            if parts and parts[0] == kind:
                tag, value = 1, parts[1:]
            elif key == "inst:" + name:
                tag, value = 2, ()
            elif key == "halo:" + name:
                tag, value = 3, ()
            elif key == kind:
                tag, value = 4, ()
            else:
                tag, value = 0, (self.index(key),)
            tags.append(tag)
            values.append(value)
        mode = tags[0] if min(tags) == max(tags) else 5
        self.body.append(mode)
        if mode == 5:
            for tag, value in zip(tags, values, strict=True):
                self.body.extend(pack(("BI", "BQI", "B", "B", "B")[tag], tag, *value))
        elif mode == 0:
            self.body.extend(column("I", [v[0] for v in values]))
        elif mode == 1:
            hashes, ordinals = zip(*values, strict=True)
            self.body.extend(column("Q", hashes))
            self.body.append(any(ordinals))
            if any(ordinals):
                self.body.extend(column("I", ordinals))

    def chunk(self, kind, items):
        objects = [obj for _, obj in items]
        boxes = [o["bbox"] for o in objects]
        x, y = boxes[0][:2]
        coords = [[], [], [], []]
        for lx, ly, hx, hy in boxes:
            for col, value in zip(coords, (lx - x, ly - y, hx - lx, hy - ly), strict=True):
                col.append(value)
            x, y = lx, ly
        if any(max(c) >= 2**63 for c in coords[2:]):
            raise BinaryLimit("bbox span exceeds i64")
        wide = any(min(c) < -(2**31) or max(c) >= 2**31 for c in coords)
        out = self.body
        out.extend(pack("IIH", self.index(kind), len(items), wide))
        self.key_column(kind, items)
        for field in ("name", "layer", "master"):
            indices = [self.index(o.get(field)) for o in objects]
            if min(indices) != max(indices):
                out.append(2)
                out.extend(column("I", indices))
            elif indices[0]:
                out.extend(pack("BI", 1, indices[0]))
            else:
                out.append(0)
        orient = [o.get("orient") for o in objects]
        tags = bytes(0 if v is None else 2 if isinstance(v, str) else 1 for v in orient)
        out.append(any(tags))
        if any(tags):
            out.extend(tags)
            out.extend(column("q", [v for v, t in zip(orient, tags, strict=True) if t == 1]))
            out.extend(
                column("I", [self.index(v) for v, t in zip(orient, tags, strict=True) if t == 2])
            )
        out.extend(pack("qq", *boxes[0][:2]))
        for c in coords:
            out.extend(column("q" if wide else "i", c))
        nets = [v if isinstance(v := o.get("net_kind"), str) else None for o in objects]
        tags = bytes(NET.index(v) if v in NET else 4 for v in nets)
        mode = tags[0] if min(tags) == max(tags) else 4
        out.append(mode)
        if mode == 4:
            out.extend(tags)
            out.extend(
                column("I", [self.index(v) for t, v in zip(tags, nets, strict=True) if t == 4])
            )
        tags = bytes(
            1 if o.get("placed") is True else 2 if o.get("placed") is False else 0 for o in objects
        )
        mode = tags[0] if min(tags) == max(tags) else 3
        out.append(mode)
        if mode == 3:
            out.extend(tags)
        segments = []
        pins, extras = [], []
        for i, o in enumerate(objects):
            extra = {
                k: v
                for k, v in o.items()
                if k not in COLUMNS
                or (v is None and k in {"orient", "segment"})
                or (k == "placed" and type(v) is not bool)
                or (k == "net_kind" and not isinstance(v, str))
            }
            if "pins" in o:
                pins.append((i, o["pins"]))
            if (s := o.get("segment")) is not None:
                if (
                    isinstance(s, dict)
                    and s.keys() == {"begin", "end", "width"}
                    and all(isinstance(s[k], list) and len(s[k]) == 2 for k in ("begin", "end"))
                    and all(
                        type(v) is int and -(2**63) <= v < 2**63
                        for v in (*s["begin"], *s["end"], s["width"])
                    )
                ):
                    segments.append((i, *s["begin"], *s["end"], s["width"]))
                else:
                    extra["segment"] = s
            if extra:
                extras.append((i, extra))
        out.append(bool(segments))
        if segments:
            out.extend(pack("I", len(segments)))
            for fmt, c in zip("Iqqqqq", zip(*segments, strict=True), strict=True):
                out.extend(column(fmt, c))
        for entries in (pins, extras):
            block = bytearray(pack("I", len(entries))) if entries else bytearray()
            for i, value in entries:
                raw = compact_json(value)
                block.extend(pack("II", i, len(raw)))
                block.extend(raw)
            out.extend(pack("Q", bounded(len(block), 4 << 30)))
            out.extend(block)


def encode_binary_delta(payload: dict) -> bytes:
    writer = Writer()
    out = writer.body
    upsert = payload["upsert"]
    bounded(len(upsert), 16_000_000)
    grids, remaining = extract_regular_grids(upsert)
    out.extend(pack("I", bounded(len(grids), 1_000_000)))
    for g in grids:
        out.extend(
            pack(
                GRID_FORMAT,
                *(writer.index(g[k]) for k in ("kind", "layer", "name")),
                *(g[k] for k in GRID_FIELDS),
            )
        )
    groups = defaultdict(list)
    for k, o in remaining.items():
        groups[o["kind"]].append((k, o))
    del remaining
    count_position = len(out)
    out.extend(pack("I", 0))
    chunk_count = 0
    for kind, items in groups.items():
        for i in range(0, len(items), 16384):
            chunk = sorted(
                items[i : i + 16384],
                key=lambda p: (
                    p[1].get("layer", ""),
                    p[1].get("name", ""),
                    p[1]["bbox"][1],
                    p[1]["bbox"][0],
                ),
            )
            # Rebase before a jump between valid endpoints exceeds signed i64.
            start = 0
            for j in range(1, len(chunk)):
                a, b = chunk[j - 1][1]["bbox"], chunk[j][1]["bbox"]
                if any(not -(2**63) <= b[k] - a[k] < 2**63 for k in (0, 1)):
                    writer.chunk(kind, chunk[start:j])
                    chunk_count += 1
                    start = j
            writer.chunk(kind, chunk[start:])
            chunk_count += 1
    struct.pack_into("<I", out, count_position, chunk_count)

    def key_list(field):
        keys = payload.get(field, ())
        out.extend(pack("I", bounded(len(keys), 16_000_000)))
        for key in keys:
            out.extend(writer.key(key))

    key_list("remove")
    translate = payload.get("translate", {})
    out.extend(pack("I", bounded(len(translate), 16_000_000)))
    for key, offset in translate.items():
        out.extend(writer.key(key))
        out.extend(pack("qq", *offset))
    checkpoint, incremental = payload["checkpoint"], payload.get("incremental_state", False)
    for fields, deleted in state_sections(checkpoint, incremental):
        for field in fields:
            key_list(field)
        raw = compact_json(payload.get(deleted, {}))
        out.extend(pack("Q", len(raw)))
        out.extend(raw)
    base = payload.get("base_checkpoint")
    flags = checkpoint | ((base is not None) << 1) | (incremental << 2)
    header = bytearray(
        pack(
            "4sHHIqIII",
            b"ERB1",
            1,
            flags,
            payload["sequence"],
            payload["base_revision"],
            base or 0,
            len(upsert),
            bounded(len(writer.strings), 8_000_000),
        )
    )
    string_bytes = 0
    for value in writer.strings:
        raw = (value or "").encode()
        string_bytes = bounded(string_bytes + len(raw), 512 << 20)
        header.extend(pack("I", bounded(len(raw), 64 << 20)))
        header.extend(raw)
    return b"".join((header, out))


def decode_binary_delta(data: bytes) -> dict:
    from .binary_reader import decode

    return decode(data)
