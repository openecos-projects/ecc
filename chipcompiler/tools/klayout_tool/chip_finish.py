"""Chip finishing step: IO bondpad GDS overlay, halo shift, and seal ring generation.

For full-chip ``io_cell`` runs (where ICS55 IO pad ring cells are placed in the top
cell), this module:

1. Overlays ``PAD_P50_DUP_LINE_B`` on standard 30x119.5 um bondable IO cells and
   ``PAD_P50_OSC_DUP_LINE`` on 60x119.5 um ``POSCX*`` oscillator IO cells at the
   exact ``cplx_trans`` placement of each IO instance (skipping ``PCORNER``,
   ``PFILL*``, ``PCUT``, and ``PCLAMP*``).
2. Shifts the top cell by ``(+30.0 um, +30.0 um)`` to provide the pad-ring edge
   clearance inside the 24.0 um seal ring.
3. Runs the PDK's ``sealring.py`` script on the expanded ``(W + 60, H + 60)`` um
   die frame to emit the finished tapeout GDS.

For core/block-only runs without an IO pad ring (unless ``chip_finish.force_sealring``
is explicitly enabled), the input GDS is passed through unchanged with
``origin_shift_um == [0.0, 0.0]``.
"""

import gzip
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from chipcompiler.data import EccStep, SkippableStepEnum, ToolName, Workspace
from chipcompiler.data.pdk import PDK

MASTER_PREFIX = "Master_"
DEFAULT_HALO_UM = 30.0
STANDARD_BONDPAD_CELL = "PAD_P50_DUP_LINE_B"
OSC_BONDPAD_CELL = "PAD_P50_OSC_DUP_LINE"

_NON_BONDABLE_IO_EXACT: frozenset[str] = frozenset({"PCORNER", "PCUT", "PCLAMP", "PCLAMPC"})
_STANDARD_IO_EXACT: frozenset[str] = frozenset({"PDBSDU", "PDISDU"})
_STANDARD_IO_PREFIXES: tuple[str, ...] = ("PANA", "PVDD", "PVSS")
_OSC_IO_PREFIX = "POSCX"

_UNITS_RE = re.compile(r"\bUNITS\s+DISTANCE\s+MICRONS\s+(\d+)\b", re.IGNORECASE)
_DIEAREA_RE = re.compile(r"\bDIEAREA\s+([^;]+);", re.IGNORECASE | re.DOTALL)
_POINT_RE = re.compile(r"\(\s*(-?\d+)\s+(-?\d+)\s*\)")


def _strip_master_prefix(cell_name: str) -> str:
    return cell_name.removeprefix(MASTER_PREFIX)


def classify_io_bondpad(cell_name: str) -> str | None:
    """Return the bondpad master name for an ICS55 IO cell, or ``None`` if unbonded."""
    base = _strip_master_prefix(cell_name)
    if not base or base in _NON_BONDABLE_IO_EXACT:
        return None
    if base.startswith("PFILL") or base.startswith("PAD_"):
        return None
    if base.startswith(_OSC_IO_PREFIX):
        return OSC_BONDPAD_CELL
    if base in _STANDARD_IO_EXACT or base.startswith(_STANDARD_IO_PREFIXES):
        return STANDARD_BONDPAD_CELL
    return None


def is_io_ring_cell(cell_name: str) -> bool:
    """Return True if *cell_name* belongs to an ICS55 IO pad ring."""
    base = _strip_master_prefix(cell_name)
    if not base:
        return False
    return (
        classify_io_bondpad(base) is not None
        or base in _NON_BONDABLE_IO_EXACT
        or base.startswith("PFILL")
    )


def parse_def_diearea_um(def_path: Path | None) -> tuple[float, float] | None:
    """Parse ``DIEAREA`` width and height in microns from a plain or gzipped DEF file."""
    if def_path is None or not def_path.is_file():
        return None
    opener = gzip.open if def_path.suffix == ".gz" else open
    try:
        with opener(def_path, "rt", encoding="utf-8", errors="replace") as handle:
            head_lines: list[str] = []
            for _ in range(200):
                line = handle.readline()
                if not line:
                    break
                head_lines.append(line)
                if "COMPONENTS" in line:
                    break
    except OSError:
        return None

    text = "".join(head_lines)
    units_match = _UNITS_RE.search(text)
    units = int(units_match.group(1)) if units_match else 1000
    if units <= 0:
        return None
    die_match = _DIEAREA_RE.search(text)
    if not die_match:
        return None
    points = [(int(x), int(y)) for x, y in _POINT_RE.findall(die_match.group(1))]
    if len(points) < 2:
        return None
    xs = [pt[0] for pt in points]
    ys = [pt[1] for pt in points]
    width_um = (max(xs) - min(xs)) / units
    height_um = (max(ys) - min(ys)) / units
    if width_um <= 0.0 or height_um <= 0.0:
        return None
    return (width_um, height_um)


def _force_sealring_enabled(workspace: Workspace) -> bool:
    params = getattr(workspace, "parameters", None)
    data = getattr(params, "data", params)
    if isinstance(data, dict):
        if bool(data.get("chip_finish.force_sealring")):
            return True
        nested = data.get("chip_finish")
        if isinstance(nested, dict) and bool(nested.get("force_sealring")):
            return True
    return False


def _resolve_bondpad_gds_candidates(pdk: PDK) -> list[Path]:
    candidates: list[Path] = []
    if pdk.bondpad_gds is not None:
        candidate = Path(pdk.bondpad_gds)
        if candidate.is_file():
            candidates.append(candidate)
    for gds in pdk.gds or ():
        candidate = Path(gds)
        if candidate.is_file() and candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _load_bondpad_cells(
    layout: Any,
    required_names: set[str],
    pdk: PDK,
) -> tuple[dict[str, int], Path | None]:
    """Copy required bondpad masters into *layout*; return cell-index map and source path."""
    import klayout.db as db

    cell_indices: dict[str, int] = {}
    remaining = set(required_names)
    for name in list(remaining):
        if layout.has_cell(name):
            cell_indices[name] = layout.cell(name).cell_index()
            remaining.remove(name)
    if not remaining:
        return cell_indices, Path(pdk.bondpad_gds) if pdk.bondpad_gds else None

    source_path: Path | None = None
    for candidate in _resolve_bondpad_gds_candidates(pdk):
        if not remaining:
            break
        lib = db.Layout()
        lib.read(str(candidate))
        if not math.isclose(layout.dbu, lib.dbu, rel_tol=1e-9):
            raise ValueError(
                f"Bondpad GDS DBU mismatch: design={layout.dbu}, {candidate.name}={lib.dbu}"
            )
        for name in list(remaining):
            if lib.has_cell(name):
                dst_cell = layout.create_cell(name)
                dst_cell.copy_tree(lib.cell(name))
                cell_indices[name] = dst_cell.cell_index()
                remaining.remove(name)
                if source_path is None:
                    source_path = candidate

    if remaining:
        missing_text = ", ".join(sorted(remaining))
        raise FileNotFoundError(
            f"Required bondpad cell(s) not found in PDK bondpad_gds/gds: {missing_text}"
        )
    return cell_indices, source_path


def _resolve_top_cell(layout: Any, design_name: str) -> Any:
    if design_name and layout.has_cell(design_name):
        return layout.cell(design_name)
    top_cells = layout.top_cells()
    if len(top_cells) == 1:
        return top_cells[0]
    raise ValueError(
        f"Cannot resolve unique top cell for design {design_name!r} "
        f"(found {[cell.name for cell in top_cells]})"
    )


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".json")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _step_rel(step_dir: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(step_dir.resolve()).as_posix()
    except ValueError:
        return str(path)


def _run_sealring_script(
    *,
    script_path: Path,
    input_gds: Path,
    output_gds: Path,
    die_width_um: float,
    die_height_um: float,
    top_cell_name: str,
    log_path: Path,
    timeout_s: int = 600,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        str(script_path),
        "--input",
        str(input_gds),
        "--output",
        str(output_gds),
        "--die-width",
        f"{die_width_um:.6f}",
        "--die-height",
        f"{die_height_um:.6f}",
        "--top-cell",
        top_cell_name,
    ]
    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_text = completed.stdout or ""
    if completed.stderr:
        if log_text and not log_text.endswith("\n"):
            log_text += "\n"
        log_text += completed.stderr
    log_path.write_text(log_text, encoding="utf-8")
    return completed


def run_chip_finish(workspace: Workspace, step: EccStep) -> bool:
    """Execute the post-harden ``chip_finish`` KLayout step."""
    import klayout.db as db

    log = getattr(workspace, "logger", None) or logging.getLogger(__name__)
    design_name = getattr(getattr(workspace, "design", None), "name", "") or ""
    step_dir = Path(step.directory) if step.directory else Path(workspace.directory)

    input_gds = Path(step.input.gds) if step.input and step.input.gds else None
    if input_gds is None or not input_gds.is_file() or input_gds.stat().st_size == 0:
        log.error("chip_finish: missing or empty input GDS: %s", input_gds)
        return False

    output_gds = (
        Path(step.output.gds)
        if step.output and step.output.gds
        else step_dir / "output" / f"{design_name or 'design'}.gds"
    )
    feature_step = (
        Path(step.feature.step)
        if step.feature and step.feature.step
        else step_dir / "feature" / f"{SkippableStepEnum.CHIP_FINISH.value}.step.json"
    )
    data_dir = Path(step.data.dir) if step.data and step.data.dir else step_dir / "data"
    log_dir = Path(step.log.dir) if step.log and step.log.dir else step_dir / "log"
    for directory in (output_gds.parent, feature_step.parent, data_dir, log_dir):
        directory.mkdir(parents=True, exist_ok=True)

    layout = db.Layout()
    layout.read(str(input_gds))
    try:
        top_cell = _resolve_top_cell(layout, design_name)
    except ValueError as exc:
        log.error("chip_finish: %s", exc)
        return False

    io_ring_present = False
    bondpad_targets: list[tuple[str, Any]] = []
    for inst in top_cell.each_inst():
        child_name = layout.cell_name(inst.cell_index)
        if is_io_ring_cell(child_name):
            io_ring_present = True
        pad_name = classify_io_bondpad(child_name)
        if pad_name is not None:
            bondpad_targets.append((pad_name, inst.cplx_trans))

    input_def = Path(step.input.def_) if step.input and step.input.def_ else None
    die_um = parse_def_diearea_um(input_def)
    if die_um is None:
        bbox = top_cell.dbbox()
        if not bbox.empty() and bbox.width() > 0.0 and bbox.height() > 0.0:
            die_um = (bbox.width(), bbox.height())

    force_sealring = _force_sealring_enabled(workspace)
    if not io_ring_present and not force_sealring:
        shutil.copy2(input_gds, output_gds)
        inner_list = [round(die_um[0], 6), round(die_um[1], 6)] if die_um else [0.0, 0.0]
        _write_json_atomic(
            feature_step,
            {
                "schema_version": 1,
                "step": SkippableStepEnum.CHIP_FINISH.value,
                "tool": ToolName.KLAYOUT.value,
                "mode": "core_passthrough",
                "top_cell": top_cell.name,
                "input_gds": str(input_gds),
                "output_gds": _step_rel(step_dir, output_gds),
                "bondpads_placed": 0,
                "bondpads_by_type": {},
                "sealring_generated": False,
                "origin_shift_um": [0.0, 0.0],
                "inner_die_um": inner_list,
                "outer_die_um": inner_list,
            },
        )
        return True

    pdk = workspace.pdk
    if pdk is None:
        log.error("chip_finish: workspace.pdk is required for full-chip finishing")
        return False
    sealring_script = (
        Path(pdk.klayout_sealring_script) if pdk.klayout_sealring_script is not None else None
    )
    if sealring_script is None or not sealring_script.is_file():
        log.error("chip_finish: missing PDK klayout_sealring_script: %s", sealring_script)
        return False
    if die_um is None:
        log.error("chip_finish: cannot determine inner die size from DEF DIEAREA or GDS bbox")
        return False

    bondpad_counts: Counter[str] = Counter()
    bondpad_source: Path | None = None
    if bondpad_targets:
        required_pads = {pad_name for pad_name, _ in bondpad_targets}
        try:
            pad_indices, bondpad_source = _load_bondpad_cells(layout, required_pads, pdk)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            log.error("chip_finish: %s", exc)
            return False
        for pad_name, trans in bondpad_targets:
            top_cell.insert(db.CellInstArray(pad_indices[pad_name], trans))
            bondpad_counts[pad_name] += 1

    shift_dbu = round(DEFAULT_HALO_UM / layout.dbu)
    top_cell.transform(db.Trans(shift_dbu, shift_dbu))

    shifted_gds = data_dir / f"{top_cell.name}_bondpad_shifted.gds"
    save_opts = db.SaveLayoutOptions()
    save_opts.write_context_info = False
    layout.write(str(shifted_gds), save_opts)

    inner_w_um, inner_h_um = die_um
    outer_w_um = inner_w_um + 2.0 * DEFAULT_HALO_UM
    outer_h_um = inner_h_um + 2.0 * DEFAULT_HALO_UM

    completed = _run_sealring_script(
        script_path=sealring_script,
        input_gds=shifted_gds,
        output_gds=output_gds,
        die_width_um=outer_w_um,
        die_height_um=outer_h_um,
        top_cell_name=top_cell.name,
        log_path=log_dir / "chip_finish_sealring.log",
    )
    if completed.returncode != 0 or not output_gds.is_file() or output_gds.stat().st_size == 0:
        log.error(
            "chip_finish: sealring.py failed (rc=%d): %s",
            completed.returncode,
            (completed.stderr or completed.stdout or "").strip(),
        )
        return False

    _write_json_atomic(
        feature_step,
        {
            "schema_version": 1,
            "step": SkippableStepEnum.CHIP_FINISH.value,
            "tool": ToolName.KLAYOUT.value,
            "mode": "io_chip",
            "top_cell": top_cell.name,
            "input_gds": str(input_gds),
            "output_gds": _step_rel(step_dir, output_gds),
            "bondpad_gds": str(bondpad_source) if bondpad_source else None,
            "sealring_script": str(sealring_script),
            "bondpads_placed": sum(bondpad_counts.values()),
            "bondpads_by_type": dict(sorted(bondpad_counts.items())),
            "sealring_generated": True,
            "origin_shift_um": [DEFAULT_HALO_UM, DEFAULT_HALO_UM],
            "inner_die_um": [round(inner_w_um, 6), round(inner_h_um, 6)],
            "outer_die_um": [round(outer_w_um, 6), round(outer_h_um, 6)],
        },
    )
    return True
