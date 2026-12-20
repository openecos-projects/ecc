"""DEF ``PINS`` and ``SPECIALNETS`` GDS datatype-6 port label stamper for KLayout LVS.

``ics55.lvs`` attaches top-level net labels from GDS datatype 6 text layers
(``(81, 6)``..``(85, 6)``, ``(103, 6)``, ``(123, 6)``). This module reads pin
and PG rail coordinates from DEF and stamps ``klayout.db.Text`` labels into a
working copy of the GDS without mutating the upstream GDS in place.

The copy also gets its library cell names back: the harden GDS keeps the ECC
writer's ``Master_<cell>`` names, which no schematic subcircuit carries, so
KLayout could not pair the cells and compared the whole design flat.
"""

import json
import math
import re
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from chipcompiler.data.handshake.messages import UpstreamResponse
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import SkippableStepEnum, StateEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.artifacts.source import pin_accepted_source
from chipcompiler.tools.ecc.gds_merge import MASTER_PREFIX
from chipcompiler.tools.klayout_tool.def_text import (
    extract_def_section,
    read_def_text,
    split_def_statements,
    unescape_def_name,
)

if TYPE_CHECKING:
    import klayout.db as db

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
    text = read_def_text(path)
    dbu_per_um = _parse_units_dbu_per_um(text)

    labels: list[PortLabel] = []
    layer_re = re.compile(
        r"\+\s*LAYER\s+(\S+)(?:\s+MASK\s+\d+)?(?:\s+SPACING\s+\d+|\s+DESIGNRULEWIDTH\s+\d+)?"
        r"\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)"
    )
    placed_re = re.compile(r"\+\s*(?:PLACED|FIXED|COVER)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s*(\S+)")

    for stmt in split_def_statements(extract_def_section(text, "PINS")):
        net_match = re.search(r"\+\s*NET\s+(\S+)", stmt)
        parts = stmt.split()
        raw_name = net_match.group(1) if net_match else (parts[1] if len(parts) > 1 else "")
        pin_name = unescape_def_name(raw_name)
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

    for stmt in split_def_statements(extract_def_section(text, "SPECIALNETS")):
        header = stmt.split("+", 1)[0]
        parts = header.split()
        if len(parts) < 2:
            continue
        net_name = unescape_def_name(parts[1])
        special_label = _extract_special_net_label(net_name, stmt, dbu_per_um)
        if special_label is not None:
            labels.append(special_label)

    return labels


def _is_inside(path: Path, directory: Path) -> bool:
    return path.resolve().is_relative_to(directory.resolve())


def chip_finish_origin_shift(workspace: Workspace, input_gds: Path) -> tuple[float, float]:
    """The origin shift (um) of the ``chip_finish`` run that produced *input_gds*.

    The shift applies only when *input_gds* is this flow's ``chip_finish`` output,
    or the output of a ``dummy_fill`` step recorded after it (which consumes it).
    Any other GDS (for example the unshifted harden GDS, when ``chip_finish`` was
    skipped on this run) gets ``(0.0, 0.0)``. When the lineage matches, the
    ``chip_finish`` step must have succeeded and its summary must carry a valid
    ``origin_shift_um``; otherwise this raises instead of guessing.
    """
    names = [str(entry.get("name")) for entry in workspace.flow.steps()]
    finish = SkippableStepEnum.CHIP_FINISH.value
    fill = SkippableStepEnum.DUMMY_FILL.value
    if finish not in names:
        return (0.0, 0.0)
    directories = StepDirectories.of(workspace)
    finish_dir = directories.path(finish)
    fill_dir = directories.path(fill)
    snapshot = None
    with ExitStack() as pins:
        try:
            if _is_inside(input_gds, finish_dir / ".generations"):
                producer = finish_dir
            elif fill in names and _is_inside(input_gds, fill_dir / ".generations"):
                producer = fill_dir
            else:
                producer = None
            if producer is not None:
                relative = input_gds.resolve().relative_to((producer / ".generations").resolve())
                if len(relative.parts) < 3 or relative.parts[1] != "output":
                    raise ValueError(f"Unexpected committed GDS path {input_gds}")
                link = UpstreamResponse(producer.name, relative.parts[0], require_committed=True)
                snapshot, response = pin_accepted_source(producer.parent, link, pins)
                artifact = Path(*relative.parts[1:])
                if (
                    response.design.gds != producer / artifact
                    or snapshot.resolve(artifact.as_posix()) != input_gds.resolve()
                ):
                    raise ValueError(f"GDS does not match its accepted producer: {input_gds}")
                if producer == fill_dir:
                    source = response.design_source
                    if source is None or source.step_directory != finish_dir.name:
                        return (0.0, 0.0)
                    snapshot, response = pin_accepted_source(finish_dir.parent, source, pins)
                if response.step != finish:
                    raise ValueError("Unexpected chip_finish producer")
                summary = snapshot.resolve(f"feature/{finish}.step.json")
                if summary is None:
                    raise ValueError("Missing committed chip_finish summary")
            else:
                from_finish = _is_inside(input_gds, finish_dir / "output")
                from_fill = (
                    fill in names
                    and names.index(fill) > names.index(finish)
                    and _is_inside(input_gds, fill_dir / "output")
                )
                if not (from_finish or from_fill):
                    return (0.0, 0.0)
                if (finish_dir / ".generations").exists() or (
                    from_fill and (fill_dir / ".generations").exists()
                ):
                    raise ValueError("Cannot bind a mutable GDS to a committed origin shift")
                summary = finish_dir / "feature" / f"{finish}.step.json"
            entry = workspace.flow.get_step(finish)
            if entry is None or entry.get("state") != StateEnum.Success.value:
                raise ValueError(
                    f"{finish} did not succeed in this flow; its origin shift is unverified"
                )
            if (
                snapshot is not None
                and snapshot.head is not None
                and (
                    entry.get("active_generation_id", snapshot.head.active_generation_id)
                    != snapshot.head.active_generation_id
                    or entry.get("manifest_sha256", snapshot.head.manifest_sha256)
                    != snapshot.head.manifest_sha256
                )
            ):
                raise ValueError("Unaccepted chip_finish generation")
            return _read_shift(summary)
        except WorkspaceError as exc:
            raise ValueError(f"Unverified chip_finish origin shift: {exc}") from exc


def _read_shift(summary_path: Path) -> tuple[float, float]:
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"unreadable chip_finish summary {summary_path}: {exc}") from exc
    raw = payload.get("origin_shift_um") if isinstance(payload, dict) else None
    if not (
        isinstance(raw, list)
        and len(raw) == 2
        and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            for v in raw
        )
    ):
        raise ValueError(f"chip_finish summary has no valid origin_shift_um: {summary_path}")
    return (float(raw[0]), float(raw[1]))


def restore_library_cell_names(layout: "db.Layout") -> int:
    """Rename every ``Master_<cell>`` in *layout* to ``<cell>``; return how many were renamed.

    Raises ValueError when ``<cell>`` already names another cell, since two
    cells cannot share a name in the GDS.
    """
    masters = [cell for cell in layout.each_cell() if cell.name.startswith(MASTER_PREFIX)]
    for cell in masters:
        name = cell.name.removeprefix(MASTER_PREFIX)
        if layout.has_cell(name):
            raise ValueError(f"Cannot rename {cell.name!r}: the GDS already has a cell {name!r}")
        cell.name = name
    return len(masters)


def stamp_def_port_labels_on_gds(
    input_gds: Path | str,
    def_path: Path | str,
    output_gds: Path | str,
    top_cell: str,
    *,
    origin_shift_um: tuple[float, float] = (0.0, 0.0),
) -> list[PortLabel]:
    """Stamp DEF ``PINS`` and ``SPECIALNETS`` text labels on datatype 6 into *output_gds*.

    The written copy also has its library cell names restored
    (:func:`restore_library_cell_names`), so LVS compares it cell by cell.
    """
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
    restore_library_cell_names(layout)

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
