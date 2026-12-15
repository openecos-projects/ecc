"""DEF ``PINS`` and ``SPECIALNETS`` GDS datatype-6 port label stamper for KLayout LVS.

``ics55.lvs`` attaches top-level net labels from GDS datatype 6 text layers
(``(81, 6)``..``(85, 6)``, ``(103, 6)``, ``(123, 6)``). This module reads pin
and PG rail coordinates from DEF and stamps ``klayout.db.Text`` labels into a
working copy of the GDS without mutating the upstream GDS in place.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data import SkippableStepEnum, Workspace
from chipcompiler.data.step import StepDirectories
from chipcompiler.tools.klayout_tool.spice_netlist import (
    _extract_def_section,
    _split_def_statements,
    _unescape_def_name,
    read_text_maybe_gzip,
)

#: Mapping from DEF metal/poly layer names to ICS55 GDS ``(layer, datatype=6)`` text layers.
DEF_LAYER_TO_TEXT_GDS: dict[str, tuple[int, int]] = {
    "POLY": (41, 6),
    "MET1": (81, 6),
    "M1": (81, 6),
    "MET2": (82, 6),
    "M2": (82, 6),
    "MET3": (83, 6),
    "M3": (83, 6),
    "MET4": (84, 6),
    "M4": (84, 6),
    "MET5": (85, 6),
    "M5": (85, 6),
    "TM1": (103, 6),
    "T4M2": (103, 6),
    "MET6": (103, 6),
    "TM2": (123, 6),
    "RDL": (123, 6),
}


@dataclass(frozen=True)
class PortLabel:
    """A top-level port/PG text label to stamp onto a GDS text layer."""

    name: str
    layer: str
    x_um: float
    y_um: float


def _transform_pin_center(
    px: float,
    py: float,
    cx: float,
    cy: float,
    orient: str,
) -> tuple[float, float]:
    """Transform local pin-rect center ``(cx, cy)`` by DEF placement ``(px, py, orient)``."""
    code = orient.upper()
    if code == "S":
        return px - cx, py - cy
    if code == "E":
        return px + cy, py - cx
    if code == "W":
        return px - cy, py + cx
    if code == "FN":
        return px - cx, py + cy
    if code == "FS":
        return px + cx, py - cy
    if code == "FE":
        return px + cy, py + cx
    if code == "FW":
        return px - cy, py - cx
    return px + cx, py + cy


def _parse_units_dbu_per_um(def_text: str) -> float:
    match = re.search(r"^\s*UNITS\s+DISTANCE\s+MICRONS\s+(\d+(?:\.\d+)?)\s*;", def_text, re.M)
    return float(match.group(1)) if match else 1000.0


def _extract_special_net_label(net_name: str, stmt: str, dbu_per_um: float) -> PortLabel | None:
    """Extract one anchor label coordinate from a ``SPECIALNETS`` statement."""
    rect_match = re.search(
        r"\+\s*RECT\s+(\S+)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)",
        stmt,
    )
    if rect_match:
        layer = rect_match.group(1).upper()
        if layer in DEF_LAYER_TO_TEXT_GDS:
            x1, y1, x2, y2 = (int(rect_match.group(i)) for i in range(2, 6))
            return PortLabel(
                name=net_name,
                layer=layer,
                x_um=((x1 + x2) / 2.0) / dbu_per_um,
                y_um=((y1 + y2) / 2.0) / dbu_per_um,
            )

    routed_re = re.compile(
        r"(?:\+\s*ROUTED|NEW)\s+(\S+)\s+\d+(?:\s+\+\s*SHAPE\s+\S+)?"
        r"\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)(?:\s*\(\s*(-?\d+|\*)\s+(-?\d+|\*)\s*\))?",
    )
    for match in routed_re.finditer(stmt):
        layer = match.group(1).upper()
        if layer not in DEF_LAYER_TO_TEXT_GDS:
            continue
        x1 = int(match.group(2))
        y1 = int(match.group(3))
        raw_x2, raw_y2 = match.group(4), match.group(5)
        x2 = x1 if raw_x2 in (None, "*") else int(raw_x2)
        y2 = y1 if raw_y2 in (None, "*") else int(raw_y2)
        return PortLabel(
            name=net_name,
            layer=layer,
            x_um=((x1 + x2) / 2.0) / dbu_per_um,
            y_um=((y1 + y2) / 2.0) / dbu_per_um,
        )
    return None


def extract_def_port_labels(def_path: Path | str) -> list[PortLabel]:
    """Extract top-level signal pin and PG rail label locations from a DEF file."""
    path = Path(def_path)
    if not path.is_file():
        raise FileNotFoundError(f"DEF file not found: {path}")
    text = read_text_maybe_gzip(path)
    dbu_per_um = _parse_units_dbu_per_um(text)

    labels: list[PortLabel] = []
    layer_re = re.compile(
        r"\+\s*LAYER\s+(\S+)(?:\s+MASK\s+\d+)?(?:\s+SPACING\s+\d+|\s+DESIGNRULEWIDTH\s+\d+)?"
        r"\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)"
    )
    placed_re = re.compile(r"\+\s*(?:PLACED|FIXED|COVER)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s*(\S+)")

    for stmt in _split_def_statements(_extract_def_section(text, "PINS")):
        net_match = re.search(r"\+\s*NET\s+(\S+)", stmt)
        parts = stmt.split()
        raw_name = net_match.group(1) if net_match else (parts[1] if len(parts) > 1 else "")
        pin_name = _unescape_def_name(raw_name)
        layer_match = layer_re.search(stmt)
        placed_match = placed_re.search(stmt)
        if not pin_name or layer_match is None or placed_match is None:
            continue
        layer = layer_match.group(1).upper()
        if layer not in DEF_LAYER_TO_TEXT_GDS:
            continue
        x1, y1, x2, y2 = (int(layer_match.group(i)) for i in range(2, 6))
        px, py = int(placed_match.group(1)), int(placed_match.group(2))
        orient = placed_match.group(3)
        x_dbu, y_dbu = _transform_pin_center(px, py, (x1 + x2) / 2.0, (y1 + y2) / 2.0, orient)
        labels.append(
            PortLabel(
                name=pin_name,
                layer=layer,
                x_um=x_dbu / dbu_per_um,
                y_um=y_dbu / dbu_per_um,
            )
        )

    for stmt in _split_def_statements(_extract_def_section(text, "SPECIALNETS")):
        header = stmt.split("+", 1)[0]
        parts = header.split()
        if len(parts) < 2:
            continue
        net_name = _unescape_def_name(parts[1])
        special_label = _extract_special_net_label(net_name, stmt, dbu_per_um)
        if special_label is not None:
            labels.append(special_label)

    return labels


def read_chip_finish_origin_shift(workspace: Workspace) -> tuple[float, float]:
    """Read ``origin_shift_um`` from ``chip_finish.step.json`` if present, else ``(0.0, 0.0)``."""
    if not workspace.directory:
        return (0.0, 0.0)
    chip_finish_dir = StepDirectories.of(workspace).path(SkippableStepEnum.CHIP_FINISH.value)
    summary_path = chip_finish_dir / "feature" / f"{SkippableStepEnum.CHIP_FINISH.value}.step.json"
    if not summary_path.is_file():
        return (0.0, 0.0)
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return (0.0, 0.0)
    raw = payload.get("origin_shift_um")
    if (
        isinstance(raw, list)
        and len(raw) == 2
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in raw)
    ):
        return (float(raw[0]), float(raw[1]))
    return (0.0, 0.0)


def stamp_def_port_labels_on_gds(
    input_gds: Path | str,
    def_path: Path | str,
    output_gds: Path | str,
    top_cell: str,
    *,
    origin_shift_um: tuple[float, float] = (0.0, 0.0),
) -> list[PortLabel]:
    """Stamp DEF ``PINS`` and ``SPECIALNETS`` text labels on datatype 6 into *output_gds*."""
    in_path = Path(input_gds)
    if not in_path.is_file() or in_path.stat().st_size == 0:
        raise FileNotFoundError(f"Input GDS file not found or empty: {in_path}")

    labels = extract_def_port_labels(def_path)
    dx_um, dy_um = origin_shift_um

    import klayout.db as db

    layout = db.Layout()
    layout.read(str(in_path))
    cell = layout.cell(top_cell)
    if cell is None:
        raise ValueError(f"Top cell {top_cell!r} not found in GDS {in_path}")

    stamped: list[PortLabel] = []
    for label in labels:
        gds_pair = DEF_LAYER_TO_TEXT_GDS.get(label.layer)
        if gds_pair is None:
            continue
        shifted_x = label.x_um + dx_um
        shifted_y = label.y_um + dy_um
        x_dbu = round(shifted_x / layout.dbu)
        y_dbu = round(shifted_y / layout.dbu)
        layer_idx = layout.layer(gds_pair[0], gds_pair[1])
        cell.shapes(layer_idx).insert(db.Text(label.name, x_dbu, y_dbu))
        stamped.append(
            PortLabel(
                name=label.name,
                layer=label.layer,
                x_um=shifted_x,
                y_um=shifted_y,
            )
        )

    out_path = Path(output_gds)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    layout.write(str(out_path))
    return stamped
