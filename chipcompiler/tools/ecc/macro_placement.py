"""Apply manual macro locations to a live ECCDB or a staged workspace snapshot."""

from importlib import import_module
from math import modf

from chipcompiler.data.workspace.macro_location import validate_placements

_ORIENT = {
    "R0": "N",
    "R90": "W",
    "R180": "S",
    "R270": "E",
    "MX": "FS",
    "MY": "FN",
    "MX90": "FW",
    "MY90": "FE",
}
# LibraryCellMasterType::{kBlock,kBlockBlackbox,kBlockSoft} in ECCDB's Python ABI.
_BLOCK_TYPES = {4, 5, 6}


def _dbu(microns, units):
    # Match iFP's double multiplication and std::round (ties away from zero).
    fraction, whole = modf(float(microns) * units)
    if not -(2**31) <= whole < 2**31:
        raise ValueError("Macro coordinate outside DBU range")
    return int(whole) + (fraction >= 0.5) - (fraction <= -0.5)


def _matches(instance, x, y, orient, status):
    return instance is not None and (
        instance["origin"].x,
        instance["origin"].y,
        instance["orient"],
        instance["status"],
    ) == (x, y, orient, status)


def _bounds(master, x, y, orient):
    width, height = master["width"], master["height"]
    if orient.name in {"E", "W", "FE", "FW"}:
        width, height = height, width
    return x, y, x + width, y + height


def _validate_bounds(database, masters, projected):
    area = database.floorplan.core_bounds or database.floorplan.die_bounds
    if area is None:
        raise ValueError("Missing placement area")
    occupied = {}
    for row in database.netlist.instances():
        master = masters.get(row["master_id"])
        if master and master["type"] in _BLOCK_TYPES and row["name"] not in projected:
            raise ValueError(f"Missing placement for macro: {row['name']}")
    for name, (x, y, right, top) in projected.items():
        if x < area.ll_x or y < area.ll_y or right > area.ur_x or top > area.ur_y:
            raise ValueError(f"Macro outside placement area: {name}")
        for other, (lx, ly, hx, hy) in occupied.items():
            if x < hx and y < hy and right > lx and top > ly:
                raise ValueError(f"Macro {name} overlaps {other}")
        occupied[name] = x, y, right, top


def apply_manual_placements(database, placements, *, verify_only=False):
    """Validate the entire batch before mutating. Tcl places each macro as FIXED."""
    errors = validate_placements(placements)
    if errors:
        raise ValueError("; ".join(errors))
    native = import_module("ecc_tools_bin.ecc_py").eccdb
    units = database.info()["dbu_per_micron"]
    if units <= 0:
        raise ValueError("Invalid database units")
    masters = {master["id"]: master for master in database.library.cell_masters()}
    projected = {}
    changes = []
    for entry in placements:
        name = entry["instance"]
        instance = database.netlist.find_instance(name)
        if instance is None:
            raise ValueError(f"Unknown macro instance: {name}")
        master = masters[instance["master_id"]]
        if master["type"] not in _BLOCK_TYPES:
            raise ValueError(f"Instance is not a block macro: {name}")
        x, y = (_dbu(entry[axis], units) for axis in ("x", "y"))
        orient = getattr(native.Orientation, _ORIENT[entry["orientation"]])
        status = native.PlacementStatus.FIXED
        projected[name] = _bounds(master, x, y, orient)
        if not _matches(instance, x, y, orient, status):
            if verify_only:
                raise ValueError(f"ECCDB macro readback mismatch: {name}")
            changes.append((instance["id"], x, y, orient, status))
    if not verify_only:
        _validate_bounds(database, masters, projected)
    for instance_id, x, y, orient, status in changes:
        database.netlist.place_instance(instance_id, native.Point(x, y), orient, status)
    return bool(changes)


def stage_macro_snapshot(request, stage, db_type):
    database = db_type.open_binary(request["source"])
    placements = request["placements"]
    if not apply_manual_placements(database, placements):
        return {"changed": False}
    target = stage / "design.edb"
    database.write_binary(target, codec=request["codec"])
    del database
    reopened = db_type.open_binary(target)
    apply_manual_placements(reopened, placements, verify_only=True)
    if request["export_def"]:
        reopened.write_def(stage / "layout.def.gz")
    return {"changed": True}
