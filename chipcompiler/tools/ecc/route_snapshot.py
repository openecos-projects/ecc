"""Validate Native route translations in the isolated ECCDB worker."""

import mmap
import struct
from bisect import bisect_right
from pathlib import Path

from .binary_v3_toc import BUNDLE_DOMAIN, inspect_binary_v3

# BinaryV3Schema.h, CompactRoutingHeader schema 1.0. Compare canonical
# uncompressed archives so an input codec change cannot hide unrelated edits.
_NETLIST = 9
_ROUTING = 10
_NET = struct.Struct("<QIHBB")
_TABLE = struct.Struct("<QII")
_WIRE = struct.Struct("<Q16IQQ")
_SEGMENT = struct.Struct("<IiiiiI")
_VIA = struct.Struct("<IIiiII")


def _equal(left, right, start, end):
    for pos in range(start, end, 1024 * 1024):
        stop = min(pos + 1024 * 1024, end)
        if left[pos:stop] != right[pos:stop]:
            raise ValueError("Unexpected change outside route coordinates")


def _changed_shapes(left, right, start, end, record):
    # Skip large unchanged runs without creating a Python object per shape.
    block = record.size * 4096
    for pos in range(start, end, block):
        stop = min(pos + block, end)
        if left[pos:stop] == right[pos:stop]:
            continue
        for offset in range(pos, stop, record.size):
            before = record.unpack_from(left, offset)
            after = record.unpack_from(right, offset)
            if before == after:
                continue
            if record is _SEGMENT:
                valid = (
                    before[0] == after[0]
                    and before[5] == after[5]
                    and before[3] - before[1] == after[3] - after[1]
                    and before[4] - before[2] == after[4] - after[2]
                )
            else:
                valid = before[:2] == after[:2] and before[4:] == after[4:]
            if not valid:
                raise ValueError("Expected a segment or VIA translation")
            axis = 1 if record is _SEGMENT else 2
            yield (
                (offset - start) // record.size,
                after[axis] - before[axis],
                after[axis + 1] - before[axis + 1],
            )


def _special_net(left, chunk, index):
    # NetlistCsrHeader.nets maps WirePod.net_index directly to NetPod.special.
    # Avoid materializing every net and its pins for a single PDN edit.
    if (chunk.schema, chunk.minor, chunk.codec) != (1, 2, 0):
        raise ValueError("Unsupported netlist format")
    offset, count, stride = _TABLE.unpack_from(left, chunk.offset)
    if stride != _NET.size or index >= count or offset + count * stride > chunk.raw_bytes:
        raise ValueError("Invalid route net index")
    return _NET.unpack_from(left, chunk.offset + offset + index * stride)[-1] == 1


def _validate_routes(left, right, chunk, netlist, step):
    if (chunk.schema, chunk.minor, chunk.codec) != (1, 0, 0):
        raise ValueError("Unsupported compact routing format")
    base = chunk.offset
    limit = base + chunk.raw_bytes
    wires, count, stride = _TABLE.unpack_from(left, base)
    if stride != _WIRE.size or wires < 112 or base + wires + count * stride > limit:
        raise ValueError("Invalid wire table")
    cursor = base + wires + count * stride
    _equal(left, right, base, cursor)
    changed = []
    for table, record, first in ((2, _SEGMENT, 6), (3, _VIA, 8)):
        offset, size, stride = _TABLE.unpack_from(left, base + table * _TABLE.size)
        start = base + offset
        end = start + size * stride
        if stride != record.size or start < cursor or end > limit:
            raise ValueError("Invalid route table")
        _equal(left, right, cursor, start)
        cursor = end

        # The V3 writer appends each wire's shapes in WirePod order.
        # Use the last matching start to skip empty ranges in logarithmic time.
        def first_shape(i, field=first):
            return _WIRE.unpack_from(left, base + wires + i * _WIRE.size)[field]

        for index, dx, dy in _changed_shapes(left, right, start, end, record):
            owner = bisect_right(range(count), index, key=first_shape) - 1
            if owner < 0:
                raise ValueError("Missing owner for route shape")
            wire = _WIRE.unpack_from(left, base + wires + owner * _WIRE.size)
            if not wire[first] <= index < wire[first] + wire[first + 1]:
                raise ValueError("Invalid wire shape range")
            if wire[3] in (1, 2) or (
                step == "post_floorplan" and not _special_net(left, netlist, wire[1])
            ):
                raise ValueError("Protected wire or non-PDN edit")
            changed.append((wire[0], record is _VIA, index - wire[first], dx, dy))
    _equal(left, right, cursor, limit)
    return changed


def _validate(source, candidate, step):
    original = inspect_binary_v3(source)
    edited = inspect_binary_v3(candidate)
    if (
        original != edited
        or _ROUTING not in original.chunks
        or _NETLIST not in original.chunks
        or any(chunk.codec != 0 for chunk in edited.chunks.values())
    ):
        raise ValueError("Route snapshot changed the design structure")
    with (
        source.open("rb") as a,
        candidate.open("rb") as b,
        mmap.mmap(a.fileno(), 0, access=mmap.ACCESS_READ) as left,
        mmap.mmap(b.fileno(), 0, access=mmap.ACCESS_READ) as right,
    ):
        for kind, chunk in original.chunks.items():
            if kind != _ROUTING:
                _equal(left, right, chunk.offset, chunk.offset + chunk.raw_bytes)
        return _validate_routes(
            left, right, original.chunks[_ROUTING], original.chunks[_NETLIST], step
        )


def stage_route_snapshot(request, stage, db_type):
    source = Path(request["source"])
    candidate = stage / "candidate.edb"
    for path in (source, candidate):
        if inspect_binary_v3(path).domain != BUNDLE_DOMAIN:
            raise ValueError("Route publication requires self-contained ECCDB snapshots")
    baseline = stage / "baseline.edb"
    # Native stages an uncompressed V3 bundle. Check its raw chunks against
    # a trusted reserialization before allowing the native reader to open it.
    original = db_type.open_binary(source)
    original.write_binary(baseline, codec="none")
    restore = request["action"] == "restore_routes"
    canonical = candidate
    if restore:
        # A checkpoint may use a different codec. Compare its logical content,
        # but restore its exact bytes so the previous history digest stays valid.
        canonical = stage / "restore.edb"
        db_type.open_binary(candidate).write_binary(canonical, codec="none")
    changes = _validate(baseline, canonical, request["step"])
    if changes:
        original.validate_route_translations(changes)
    elif not restore:
        raise ValueError("No route translations to publish")
    del original
    baseline.unlink()
    target = stage / "design.edb"
    if restore:
        candidate.replace(target)
    else:
        db_type.open_binary(candidate).write_binary(target, codec=request["codec"])
    reopened = db_type.open_binary(target)
    if request["export_def"]:
        reopened.write_def(stage / "layout.def.gz")
    if gds := request.get("gds"):
        _export_filler_gds(reopened, stage / "layout.gds", gds)
    return {"applied_count": len(changes)}


def _export_filler_gds(database, output, options):
    from .eccdb_module import eccdb_capability

    libraries = options["lib_gds_paths"]
    if not options["layer_map_path"]:
        raise ValueError("PDK layer mapping file is required for GDS export")
    if not eccdb_capability("GDS_TRANSITIVE_LIBRARY_MERGE") or not eccdb_capability(
        "GDS_EXPORT_REPORT"
    ):
        raise ValueError("Native GDS merge reporting is required for Filler edits")
    if any(not Path(path).is_file() for path in libraries):
        raise ValueError("Missing PDK GDS library for Filler edit")
    report = database.write_gds(output, options["layer_map_path"], libraries, return_report=True)
    if not report["abstract_masters"]:
        return

    # Filler permits abstract cells. A route edit must not turn a previously
    # merged cell into one. Legacy merged layouts can also use Master_ names.
    import klayout.db as db

    from .gds_merge import MASTER_PREFIX

    current = db.Layout()
    current.read(str(output))
    tops = current.top_cells()
    if len(tops) != 1:
        raise ValueError("Edited Filler GDS must have one top cell")
    previous = db.Layout()
    previous.read(options["previous"])
    # Old Filler files may have other unreferenced library cells at top level.
    old_top = previous.cell(tops[0].name)
    if old_top is None or not old_top.is_top():
        raise ValueError(f"Previous Filler GDS is missing top cell {tops[0].name}")
    old_refs = _gds_references(old_top)
    new_refs = _gds_references(tops[0])
    for name in report["abstract_masters"]:
        abstract = MASTER_PREFIX + name
        if abstract not in new_refs:
            raise ValueError(f"Edited Filler GDS is missing reported abstract {abstract}")
        if (
            name in old_refs
            or abstract not in old_refs
            or not db.LayoutDiff().compare(old_refs[abstract], new_refs[abstract], 0)
        ):
            raise ValueError(f"Filler edit would replace GDS cell {name} with an abstract")


def _gds_references(top):
    cells = (top.layout().cell(index) for index in top.each_child_cell())
    return {cell.name: cell for cell in cells if not cell.is_ghost_cell()}
