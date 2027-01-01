"""Chip finishing step: IO bondpad GDS overlay, halo shift, and seal ring generation.

For full-chip ``io_cell`` runs (where ICS55 IO pad ring cells are placed in the top
cell), this module:

1. Overlays a bondpad on every bondable IO cell at the exact ``cplx_trans`` of
   the IO instance (skipping ``PCORNER``, ``PFILL*``, ``PCUT``, and ``PCLAMP*``).
   ``bondpads.plan_bondpads`` picks single-row P50 pads when the IO cells are spread
   enough, else staggered P55 pads, and fails when neither fits.
2. Shifts the top cell by ``(+30.0 um, +30.0 um)`` to provide the pad-ring edge
   clearance inside the 24.0 um seal ring.
3. Runs the PDK's ``sealring.py`` script on the expanded ``(W + 60, H + 60)`` um
   die frame to emit the finished tapeout GDS.

For core/block-only runs without an IO pad ring (unless ``chip_finish.force_sealring``
is explicitly enabled), the input GDS is passed through unchanged with
``origin_shift_um == [0.0, 0.0]``.
"""

import contextlib
import io
import math
import re
import runpy
import shutil
import sys
from collections import Counter
from pathlib import Path

import klayout.db as db

from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace.floorplan_pdn import (
    read_native_bondpad_settings,
    workspace_floorplan_config_path,
)
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.klayout_tool import step_io
from chipcompiler.tools.klayout_tool.bondpads import (
    BondpadTarget,
    plan_bondpads,
)
from chipcompiler.tools.klayout_tool.def_text import (
    read_def_text,
)
from chipcompiler.tools.klayout_tool.overlays import (
    _UNITS_RE,
    _bind_def_host_names,
    _classify_host_kind,
    _is_bondpad_cell,
    _is_ring_cell_for_policy,
    _iter_expanded_insts,
    _load_bondpad_policy,
    _parse_def_bondable_hosts,
    _verify_native_bondpads,
    is_io_ring_cell,
)
from chipcompiler.tools.klayout_tool.overlays import (
    classify_io_bondpad as classify_io_bondpad,
)
from chipcompiler.utility.file import ensure_path_user_rw

DEFAULT_HALO_UM = 30.0

_DIEAREA_RE = re.compile(r"\bDIEAREA\b([^;]*);", re.IGNORECASE)
_POINT_RE = re.compile(r"\(\s*(-?\d+)\s+(-?\d+)\s*\)")


def parse_def_diearea_um(def_path: Path) -> tuple[float, float]:
    """The ``DIEAREA`` width and height in microns of a plain or gzipped DEF.

    A missing DEF raises ``FileNotFoundError``; a DEF without a valid ``UNITS``
    or ``DIEAREA`` raises ``ValueError``.
    """
    if not def_path.is_file():
        raise FileNotFoundError(f"DEF does not exist: {def_path}")
    text = read_def_text(def_path)
    units_match = _UNITS_RE.search(text)
    if units_match is None or int(units_match.group(1)) <= 0:
        raise ValueError(f"DEF has no valid UNITS DISTANCE MICRONS: {def_path}")
    die_match = _DIEAREA_RE.search(text)
    points = (
        [(int(x), int(y)) for x, y in _POINT_RE.findall(die_match.group(1))] if die_match else []
    )
    if len(points) < 2:
        raise ValueError(f"DEF has no valid DIEAREA: {def_path}")
    units = int(units_match.group(1))
    width_um = (max(x for x, _ in points) - min(x for x, _ in points)) / units
    height_um = (max(y for _, y in points) - min(y for _, y in points)) / units
    if width_um <= 0.0 or height_um <= 0.0:
        raise ValueError(f"DEF DIEAREA is empty: {def_path}")
    return (width_um, height_um)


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
    layout: db.Layout,
    required_names: set[str],
    pdk: PDK,
) -> tuple[dict[str, int], Path | None]:
    """Copy required bondpad masters into *layout*; return cell-index map and source path."""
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


def _run_sealring_script(
    *,
    script_path: Path,
    input_gds: Path,
    output_gds: Path,
    die_width_um: float,
    die_height_um: float,
    top_cell_name: str,
    log_path: Path,
) -> None:
    """Run the PDK ``sealring.py`` in this process, through the ``klayout`` module.

    ``sys.executable`` is the frozen ``ecc`` app in packaged builds, not a Python
    interpreter, so the script cannot be spawned with it; ``runpy`` works in
    editable and frozen builds alike. Raises with the script's own message when
    it exits non-zero, raises or writes no output.
    """
    argv = [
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
    captured = io.StringIO()
    saved_argv = sys.argv
    failure: str | None = None
    try:
        sys.argv = argv
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            runpy.run_path(str(script_path), run_name="__main__")
    except SystemExit as exit_request:
        if exit_request.code not in (None, 0):
            failure = f"exited with {exit_request.code!r}"
    except Exception as error:
        failure = f"{type(error).__name__}: {error}"
    finally:
        sys.argv = saved_argv
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(captured.getvalue(), encoding="utf-8")
    if failure is None and (not output_gds.is_file() or output_gds.stat().st_size == 0):
        failure = "wrote no output GDS"
    if failure is not None:
        raise RuntimeError(f"{script_path.name} {failure} (log: {log_path})")


def _verify_finished_gds(path: Path, expected: str) -> None:
    layout = db.Layout()
    try:
        layout.read(str(path))
        if not any(cell.name == expected for cell in layout.top_cells()):
            raise ValueError(f"chip_finish: top cell {expected!r} not found in output GDS {path}")
    except Exception:
        step_io.discard(path)
        raise


def run_chip_finish(workspace: Workspace, step: EccStep) -> bool:
    """Execute the post-harden ``chip_finish`` KLayout step.

    Earlier outputs are removed first and every failure raises, so a failed rerun
    never leaves a stale finished GDS or summary behind.
    """
    files = step_io.step_files(step)
    cell_name = step_io.top_cell(workspace)
    input_gds = step_io.input_gds(step)
    force_sealring = step_io.bool_option(
        step_io.step_options(workspace, step.name), "force_sealring", default=False
    )
    shifted_gds = files.data_dir / f"{cell_name}_bondpad_shifted.gds"
    for target in (files.output_gds, files.feature_json, shifted_gds):
        if target.resolve() == input_gds.resolve() or (
            target.exists() and target.samefile(input_gds)
        ):
            raise ValueError(f"{step.name}: output path must differ from input GDS: {target}")
    step_io.discard(files.output_gds, files.feature_json, shifted_gds)

    layout = db.Layout()
    layout.read(str(input_gds))
    if not layout.has_cell(cell_name):
        raise ValueError(f"{step.name}: top cell {cell_name!r} not found in {input_gds}")
    top_cell = layout.cell(cell_name)

    if not step.input.def_:
        raise ValueError(f"{step.name}: the step has no input DEF to read DIEAREA from")
    input_def = Path(step.input.def_)
    die_um = parse_def_diearea_um(input_def)

    fp_path = workspace_floorplan_config_path(workspace)
    native_enabled, native_excluded = read_native_bondpad_settings(fp_path, strict=True)
    policy = _load_bondpad_policy(workspace, fp_path)

    io_ring_present = False
    bondpad_targets: list[BondpadTarget] = []
    native_present = False
    for cell_idx, trans in _iter_expanded_insts(top_cell):
        child_name = layout.cell_name(cell_idx)
        if _is_bondpad_cell(child_name, policy.known_masters):
            native_present = True
            continue
        if _is_ring_cell_for_policy(child_name, policy):
            io_ring_present = True
        pad_kind = _classify_host_kind(child_name, policy)
        if pad_kind is not None:
            bondpad_targets.append(BondpadTarget(child_name, pad_kind, trans))

    def_hosts = _parse_def_bondable_hosts(input_def, layout.dbu, policy)

    if not io_ring_present and not force_sealring:
        if native_present:
            raise ValueError(
                f"{step.name}: input GDS contains orphan native bondpad instance(s) "
                "without an IO pad ring"
            )
        if def_hosts:
            raise ValueError(
                f"{step.name}: input DEF declares {len(def_hosts)} bondable IO cell(s), "
                "but no IO pad ring instances were found in input GDS"
            )
        shutil.copy2(input_gds, files.output_gds)
        ensure_path_user_rw(files.output_gds)
        _verify_finished_gds(files.output_gds, cell_name)
        inner_list = [round(die_um[0], 6), round(die_um[1], 6)]
        step_io.write_step_json(
            workspace,
            step,
            files,
            {
                "mode": "core_passthrough",
                "input_gds": str(input_gds),
                "output_gds": files.relative(files.output_gds),
                "bondpad_scheme": None,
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
    sealring_script = step_io.pdk_file(workspace, "klayout_sealring_script")

    def_host_names = _bind_def_host_names(layout, bondpad_targets, def_hosts) if def_hosts else None

    bondpad_counts: Counter[str] = Counter()
    bondpad_source: Path | None = None
    bondpad_scheme: str | None = None
    bondpad_origin = "none"
    verified_native = _verify_native_bondpads(
        layout,
        top_cell,
        bondpad_targets,
        native_enabled=native_enabled,
        excluded_names=native_excluded,
        policy=policy,
        def_host_names=def_host_names,
    )
    if verified_native is not None:
        bondpad_scheme, bondpad_counts = verified_native
        bondpad_origin = "native_ifp"
    elif bondpad_targets:

        def load_library(names: set[str]) -> db.Layout:
            library = db.Layout()
            library.dbu = layout.dbu
            _load_bondpad_cells(library, names, pdk)
            return library

        plan = plan_bondpads(layout, top_cell, bondpad_targets, load_library, is_io_ring_cell)
        bondpad_scheme = plan.scheme
        required_pads = {pad_name for pad_name, _ in plan.placements}
        pad_indices, bondpad_source = _load_bondpad_cells(layout, required_pads, pdk)
        for pad_name, trans in plan.placements:
            top_cell.insert(db.CellInstArray(pad_indices[pad_name], trans))
            bondpad_counts[pad_name] += 1
        bondpad_origin = "klayout"

    shift_dbu = round(DEFAULT_HALO_UM / layout.dbu)
    top_cell.transform(db.Trans(shift_dbu, shift_dbu))

    save_opts = db.SaveLayoutOptions()
    save_opts.write_context_info = False
    layout.write(str(shifted_gds), save_opts)

    inner_w_um, inner_h_um = die_um
    outer_w_um = inner_w_um + 2.0 * DEFAULT_HALO_UM
    outer_h_um = inner_h_um + 2.0 * DEFAULT_HALO_UM

    _run_sealring_script(
        script_path=sealring_script,
        input_gds=shifted_gds,
        output_gds=files.output_gds,
        die_width_um=outer_w_um,
        die_height_um=outer_h_um,
        top_cell_name=cell_name,
        log_path=files.log,
    )
    _verify_finished_gds(files.output_gds, cell_name)

    step_io.write_step_json(
        workspace,
        step,
        files,
        {
            "mode": "io_chip",
            "input_gds": str(input_gds),
            "output_gds": files.relative(files.output_gds),
            "bondpad_gds": str(bondpad_source) if bondpad_source else None,
            "bondpad_origin": bondpad_origin,
            "sealring_script": str(sealring_script),
            "bondpad_scheme": bondpad_scheme,
            "bondpads_placed": sum(bondpad_counts.values()),
            "bondpads_by_type": dict(sorted(bondpad_counts.items())),
            "sealring_generated": True,
            "origin_shift_um": [DEFAULT_HALO_UM, DEFAULT_HALO_UM],
            "inner_die_um": [round(inner_w_um, 6), round(inner_h_um, 6)],
            "outer_die_um": [round(outer_w_um, 6), round(outer_h_um, 6)],
        },
    )
    return True
