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
import json
import math
import re
import runpy
import shutil
import sys
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

import klayout.db as db

from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace.floorplan_pdn import (
    read_native_bondpad_settings,
    resolve_io_cell_definition_path,
    workspace_floorplan_config_path,
)
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.gds_merge import MASTER_PREFIX
from chipcompiler.tools.klayout_tool import step_io
from chipcompiler.tools.klayout_tool.bondpads import (
    PAD_SPACING_UM,
    SCHEME_CELLS,
    BondpadTarget,
    PadKind,
    _inner_row_conflicts,
    pad_footprints,
    plan_bondpads,
)
from chipcompiler.tools.klayout_tool.def_text import (
    extract_def_section,
    read_def_text,
    split_def_statements,
    unescape_def_name,
)

DEFAULT_HALO_UM = 30.0

_NON_BONDABLE_IO_EXACT: frozenset[str] = frozenset({"PCORNER", "PCUT", "PCLAMP", "PCLAMPC"})
_OPTIONAL_RING_BOND_EXACT: frozenset[str] = frozenset({"PVDDPOC"})
_STANDARD_IO_EXACT: frozenset[str] = frozenset({"PDBSDU", "PDISDU"})
_STANDARD_IO_PREFIXES: tuple[str, ...] = ("PANA", "PVDD", "PVSS")
_OSC_IO_PREFIX = "POSCX"
_KNOWN_BONDPAD_CELLS: frozenset[str] = frozenset(
    name for kind_map in SCHEME_CELLS.values() for names in kind_map.values() for name in names
)

_UNITS_RE = re.compile(r"\bUNITS\s+DISTANCE\s+MICRONS\s+(\d+)\s*;", re.IGNORECASE)
_DIEAREA_RE = re.compile(r"\bDIEAREA\b([^;]*);", re.IGNORECASE)
_POINT_RE = re.compile(r"\(\s*(-?\d+)\s+(-?\d+)\s*\)")
_PLACED_RE = re.compile(
    r"\+\s*(?:FIXED|PLACED|COVER)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s*(N|S|E|W|FN|FS|FE|FW)\b"
)
_ALPAD_LAYER = (122, 1)
_DEF_ORIENT_TO_KLAYOUT: dict[str, tuple[int, bool]] = {
    "N": (0, False),
    "W": (90, False),
    "S": (180, False),
    "E": (270, False),
    "FS": (0, True),
    "FW": (90, True),
    "FN": (180, True),
    "FE": (270, True),
}


@dataclass(frozen=True)
class _BondpadPolicy:
    known_masters: frozenset[str]
    schemes: dict[str, dict[str, tuple[str, ...]]]
    hosts: dict[str, str]
    min_spacing_um: float
    master_footprints: dict[str, tuple[tuple[float, float, float, float], ...]]


@dataclass(frozen=True)
class _DefHostRecord:
    instance: str
    master: str
    kind: str
    ll_x: int
    ll_y: int
    angle: int
    mirror: bool


_DEFAULT_POLICY = _BondpadPolicy(
    known_masters=_KNOWN_BONDPAD_CELLS,
    schemes={
        scheme: {kind: tuple(names) for kind, names in kinds.items()}
        for scheme, kinds in SCHEME_CELLS.items()
    },
    hosts={},
    min_spacing_um=PAD_SPACING_UM,
    master_footprints={},
)


def _load_bondpad_policy(workspace: Workspace, fp_path: Path | None) -> _BondpadPolicy:
    """Load resolved ``bond_pads`` metadata from ``io_cell_definition.json`` if available."""
    def_path = resolve_io_cell_definition_path(workspace, fp_path)
    if def_path is None or not def_path.is_file():
        return _DEFAULT_POLICY
    try:
        payload = json.loads(def_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"chip_finish: unreadable IO cell definition {def_path}: {exc}") from exc
    bond_pads = payload.get("bond_pads") if isinstance(payload, dict) else None
    if not isinstance(bond_pads, dict):
        return _DEFAULT_POLICY

    masters_raw = bond_pads.get("masters") or {}
    schemes_raw = bond_pads.get("schemes") or {}
    hosts_raw = bond_pads.get("hosts") or {}
    if not (
        isinstance(masters_raw, dict)
        and isinstance(schemes_raw, dict)
        and isinstance(hosts_raw, dict)
    ):
        raise ValueError(f"chip_finish: malformed bond_pads section in {def_path}")

    master_footprints: dict[str, tuple[tuple[float, float, float, float], ...]] = {}
    for name, spec in masters_raw.items():
        if isinstance(name, str) and isinstance(spec, dict):
            raw_fps = spec.get("footprints_um")
            if isinstance(raw_fps, list) and raw_fps:
                master_footprints[name] = tuple(
                    (float(fp[0]), float(fp[1]), float(fp[2]), float(fp[3]))
                    for fp in raw_fps
                    if isinstance(fp, list) and len(fp) == 4
                )

    schemes: dict[str, dict[str, tuple[str, ...]]] = {}
    for scheme_name, kind_map in schemes_raw.items():
        if isinstance(scheme_name, str) and scheme_name and isinstance(kind_map, dict):
            schemes[scheme_name] = {
                str(kind): tuple(str(v) for v in variants)
                for kind, variants in kind_map.items()
                if isinstance(variants, list)
            }

    hosts = {
        str(k): str(v) for k, v in hosts_raw.items() if isinstance(k, str) and isinstance(v, str)
    }
    known = (
        frozenset(str(k) for k in masters_raw if isinstance(k, str) and k) or _KNOWN_BONDPAD_CELLS
    )
    spacing = float(bond_pads.get("min_spacing_micron", PAD_SPACING_UM))
    return _BondpadPolicy(
        known_masters=known,
        schemes=schemes or _DEFAULT_POLICY.schemes,
        hosts=hosts,
        min_spacing_um=spacing,
        master_footprints=master_footprints,
    )


def _classify_host_kind(cell_name: str, policy: _BondpadPolicy) -> str | None:
    base = _strip_master_prefix(cell_name)
    if not base or base in policy.known_masters:
        return None
    if policy.hosts:
        return policy.hosts.get(base)
    return classify_io_bondpad(base)


def _is_ring_cell_for_policy(cell_name: str, policy: _BondpadPolicy) -> bool:
    return _classify_host_kind(cell_name, policy) is not None or is_io_ring_cell(cell_name)


def _strip_master_prefix(cell_name: str) -> str:
    return cell_name.removeprefix(MASTER_PREFIX)


def classify_io_bondpad(cell_name: str) -> PadKind | None:
    """Return the bondpad kind an ICS55 IO cell takes, or ``None`` if unbonded."""
    base = _strip_master_prefix(cell_name)
    if not base or base in _NON_BONDABLE_IO_EXACT:
        return None
    if base.startswith("PFILL") or base.startswith("PAD_"):
        return None
    if base.startswith(_OSC_IO_PREFIX):
        return "osc"
    if base in _STANDARD_IO_EXACT or base.startswith(_STANDARD_IO_PREFIXES):
        return "standard"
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


def _is_bondpad_cell(
    cell_name: str,
    known_masters: Collection[str] = _KNOWN_BONDPAD_CELLS,
) -> bool:
    base = _strip_master_prefix(cell_name)
    return base in known_masters


def _native_bondpad_settings(workspace: Workspace) -> tuple[bool, set[str]]:
    """Return ``(enabled, excluded_instance_names)`` from the workspace floorplan config."""
    return read_native_bondpad_settings(workspace_floorplan_config_path(workspace), strict=True)


def _trans_key(trans: db.ICplxTrans, *, context: str = "instance") -> tuple[int, int, int, bool]:
    if not math.isclose(trans.mag, 1.0, abs_tol=1e-9):
        raise ValueError(f"chip_finish: {context} has non-unit magnification {trans.mag:g}")
    nearest_90 = round(trans.angle / 90.0) * 90.0
    if abs(trans.angle - nearest_90) > 1e-6:
        raise ValueError(f"chip_finish: {context} has non-orthogonal rotation {trans.angle:g} deg")
    return (int(trans.disp.x), int(trans.disp.y), round(nearest_90) % 360, bool(trans.is_mirror()))


def _iter_expanded_insts(top_cell: db.Cell) -> Iterator[tuple[int, db.ICplxTrans]]:
    """Yield ``(cell_index, elem_trans)`` expanding regular arrays element by element."""
    for inst in top_cell.each_inst():
        base_trans = inst.cplx_trans
        if inst.is_regular_array() and (inst.na > 1 or inst.nb > 1):
            for ia in range(inst.na):
                for ib in range(inst.nb):
                    shift = inst.a * ia + inst.b * ib
                    elem = db.ICplxTrans(db.Trans(shift.x, shift.y)) * base_trans
                    yield inst.cell_index, elem
        else:
            yield inst.cell_index, base_trans


def _parse_def_bondable_hosts(
    def_path: Path,
    layout_dbu: float,
    policy: _BondpadPolicy,
) -> list[_DefHostRecord]:
    """Extract placed bondable IO host instances from *def_path* in *layout_dbu* coordinates."""
    text = read_def_text(def_path)
    units_match = _UNITS_RE.search(text)
    if units_match is None or int(units_match.group(1)) <= 0:
        raise ValueError(f"DEF has no valid UNITS DISTANCE MICRONS: {def_path}")
    def_units = int(units_match.group(1))
    scale = (1.0 / def_units) / layout_dbu

    records: list[_DefHostRecord] = []
    for stmt in split_def_statements(extract_def_section(text, "COMPONENTS")):
        parts = stmt.split()
        if len(parts) < 3:
            continue
        inst_name = unescape_def_name(parts[1])
        master = unescape_def_name(parts[2])
        kind = _classify_host_kind(master, policy)
        if kind is None:
            continue
        placed = _PLACED_RE.search(stmt)
        if placed is None:
            continue
        ll_x = round(int(placed.group(1)) * scale)
        ll_y = round(int(placed.group(2)) * scale)
        angle, mirror = _DEF_ORIENT_TO_KLAYOUT[placed.group(3)]
        records.append(_DefHostRecord(inst_name, master, kind, ll_x, ll_y, angle, mirror))
    return records


def _bind_def_host_names(
    layout: db.Layout,
    targets: list[BondpadTarget],
    def_hosts: list[_DefHostRecord],
) -> dict[tuple[int, int, int, bool], str]:
    """Map each GDS host transform key to its exact DEF instance name."""
    gds_groups: dict[tuple[str, int, bool], list[tuple[tuple[int, int, int, bool], db.Box]]] = {}
    for target in targets:
        key = _trans_key(target.trans, context=f"IO host {target.io_cell!r}")
        base = _strip_master_prefix(target.io_cell)
        bbox = target.trans * layout.cell(target.io_cell).bbox()
        gds_groups.setdefault((base, key[2], key[3]), []).append((key, bbox))

    def_groups: dict[tuple[str, int, bool], list[_DefHostRecord]] = {}
    for rec in def_hosts:
        def_groups.setdefault((rec.master, rec.angle, rec.mirror), []).append(rec)

    if set(gds_groups) != set(def_groups):
        raise ValueError(
            "chip_finish: GDS IO ring host masters/orientations do not match input DEF"
        )

    tol = round(1.0 / layout.dbu)
    mapping: dict[tuple[int, int, int, bool], str] = {}
    for group_key, gds_items in gds_groups.items():
        def_items = def_groups[group_key]
        if len(gds_items) != len(def_items):
            raise ValueError(
                f"chip_finish: GDS has {len(gds_items)} {group_key[0]!r} host(s) with "
                f"orient ({group_key[1]}, mirror={group_key[2]}), but DEF has {len(def_items)}"
            )
        gds_sorted = sorted(gds_items, key=lambda item: (item[0][0], item[0][1]))
        def_sorted = sorted(def_items, key=lambda rec: (rec.ll_x, rec.ll_y))
        ref_shift: tuple[int, int] | None = None
        for (tkey, bbox), rec in zip(gds_sorted, def_sorted, strict=True):
            shift = (tkey[0] - rec.ll_x, tkey[1] - rec.ll_y)
            if ref_shift is None:
                ref_shift = shift
            elif shift != ref_shift:
                raise ValueError(
                    f"chip_finish: DEF host {rec.instance!r} ({rec.master}) position does not "
                    "match GDS instance placement"
                )
            # DEF (ll_x, ll_y) must agree with placed GDS bbox lower-left within overhang.
            if abs(bbox.left - rec.ll_x) > tol or abs(bbox.bottom - rec.ll_y) > tol:
                raise ValueError(
                    f"chip_finish: DEF host {rec.instance!r} ({rec.master}) bbox "
                    "does not align with GDS placement"
                )
            mapping[tkey] = rec.instance
    return mapping


def _native_pad_footprints(
    layout: db.Layout,
    raw_name: str,
    base_name: str,
    policy: _BondpadPolicy,
) -> list[db.Box]:
    """Validate real ALPAD bond metal and configured footprint geometry on *raw_name*."""
    boxes = pad_footprints(layout, raw_name)
    alpad_layer = layout.find_layer(*_ALPAD_LAYER)
    if alpad_layer is None:
        raise ValueError(
            f"chip_finish: native bondpad {raw_name!r} has no ALPAD layer "
            f"{_ALPAD_LAYER[0]}/{_ALPAD_LAYER[1]} geometry"
        )
    cell = layout.cell(raw_name)
    base_insts = [
        inst
        for inst in cell.each_inst()
        if re.search(r"_BASE(\$\d+)?$", layout.cell_name(inst.cell_index))
    ]
    for inst in base_insts:
        child = layout.cell(inst.cell_index)
        if db.Region(child.begin_shapes_rec(alpad_layer)).is_empty():
            raise ValueError(
                f"chip_finish: native bondpad {raw_name!r} base cell "
                f"{layout.cell_name(inst.cell_index)!r} has no ALPAD "
                f"{_ALPAD_LAYER[0]}/{_ALPAD_LAYER[1]} bond metal"
            )
    expected_fps = policy.master_footprints.get(base_name)
    if expected_fps:
        if len(boxes) != len(expected_fps):
            raise ValueError(
                f"chip_finish: native bondpad {raw_name!r} has {len(boxes)} footprint(s), "
                f"expected {len(expected_fps)}"
            )
        actual_um = sorted(
            (b.left * layout.dbu, b.bottom * layout.dbu, b.right * layout.dbu, b.top * layout.dbu)
            for b in boxes
        )
        expected_sorted = sorted(expected_fps)
        for act, exp in zip(actual_um, expected_sorted, strict=True):
            if any(abs(a - e) > 0.5 for a, e in zip(act, exp, strict=True)):
                raise ValueError(
                    f"chip_finish: native bondpad {raw_name!r} footprint {act} disagrees with "
                    f"configured definition {exp}"
                )
    return boxes


def _verify_native_bondpads(
    layout: db.Layout,
    top_cell: db.Cell,
    bondpad_targets: list[BondpadTarget],
    *,
    native_enabled: bool,
    excluded_names: Collection[str] = (),
    policy: _BondpadPolicy = _DEFAULT_POLICY,
    def_host_names: Mapping[tuple[int, int, int, bool], str] | None = None,
) -> tuple[str | None, Counter[str]] | None:
    """Verify native iFP-placed bondpads in *top_cell*.

    Returns ``None`` when native placement is inactive and no bondpad instances
    are present in the GDS (allowing the legacy KLayout overlay path to run).
    Otherwise verifies real ALPAD GDS geometry, exact 1:1 host transforms and
    host-kind/scheme consistency, exact exclusion identities, inter-pad spacing,
    and post-route inner-row conductor clearance.
    """
    native_insts: list[tuple[str, str, db.ICplxTrans]] = []
    for cell_idx, trans in _iter_expanded_insts(top_cell):
        raw_name = layout.cell_name(cell_idx)
        if _is_bondpad_cell(raw_name, policy.known_masters):
            native_insts.append((raw_name, _strip_master_prefix(raw_name), trans))

    if not native_insts and not native_enabled:
        return None

    target_by_trans: dict[tuple[int, int, int, bool], BondpadTarget] = {}
    mandatory_keys: set[tuple[int, int, int, bool]] = set()
    for target in bondpad_targets:
        key = _trans_key(target.trans, context=f"IO host {target.io_cell!r}")
        if key in target_by_trans:
            raise ValueError(
                f"chip_finish: duplicate IO host transform at "
                f"({target.trans.disp.x * layout.dbu:.2f}, "
                f"{target.trans.disp.y * layout.dbu:.2f}) um"
            )
        target_by_trans[key] = target
        if _strip_master_prefix(target.io_cell) not in _OPTIONAL_RING_BOND_EXACT:
            mandatory_keys.add(key)

    excluded_set = set(excluded_names)
    excluded_keys: set[tuple[int, int, int, bool]] = set()
    if excluded_set:
        if def_host_names is None:
            raise ValueError(
                "chip_finish: bond_pad.exclude_instances requires input DEF host identities"
            )
        name_to_key = {name: key for key, name in def_host_names.items()}
        unknown_exclusions = sorted(excluded_set - set(name_to_key))
        if unknown_exclusions:
            raise ValueError(
                "chip_finish: bond_pad.exclude_instances references unknown or non-bondable "
                f"instance(s): {', '.join(unknown_exclusions)}"
            )
        excluded_keys = {name_to_key[name] for name in excluded_set}

    expected_mandatory_keys = mandatory_keys - excluded_keys

    if not native_insts:
        if not expected_mandatory_keys:
            return None, Counter()
        raise ValueError(
            "chip_finish: native iFP bondpad placement is enabled, but the input GDS contains "
            f"0 bondpad instances for {len(expected_mandatory_keys)} expected bondable IO cell(s)"
        )

    seen_host_keys: set[tuple[int, int, int, bool]] = set()
    counts: Counter[str] = Counter()
    placed_boxes: list[tuple[int, db.Box, str]] = []
    chosen_pairs: list[tuple[str, BondpadTarget]] = []
    candidate_schemes: set[str] | None = None

    for inst_idx, (raw_name, base_name, trans) in enumerate(native_insts):
        local_boxes = _native_pad_footprints(layout, raw_name, base_name, policy)
        key = _trans_key(trans, context=f"native bondpad {raw_name!r}")
        if key not in target_by_trans:
            raise ValueError(
                f"chip_finish: native bondpad {raw_name!r} at "
                f"({trans.disp.x * layout.dbu:.2f}, {trans.disp.y * layout.dbu:.2f}) um "
                "does not match any bondable IO cell transform"
            )
        if key in excluded_keys:
            host_label = (
                def_host_names.get(key, target_by_trans[key].io_cell)
                if def_host_names
                else target_by_trans[key].io_cell
            )
            raise ValueError(
                f"chip_finish: excluded IO host {host_label!r} must not have a native bondpad "
                f"({raw_name!r})"
            )
        if key in seen_host_keys:
            raise ValueError(
                f"chip_finish: duplicate native bondpad {raw_name!r} on host at "
                f"({trans.disp.x * layout.dbu:.2f}, {trans.disp.y * layout.dbu:.2f}) um"
            )
        target = target_by_trans[key]
        matching_schemes = {
            scheme_name
            for scheme_name, kind_map in policy.schemes.items()
            if base_name in kind_map.get(target.kind, ())
        }
        if not matching_schemes:
            raise ValueError(
                f"chip_finish: native bondpad {raw_name!r} is not an allowed variant for "
                f"IO host {target.io_cell!r} (kind={target.kind!r})"
            )
        candidate_schemes = (
            matching_schemes
            if candidate_schemes is None
            else (candidate_schemes & matching_schemes)
        )
        if not candidate_schemes:
            raise ValueError(
                f"chip_finish: native bondpad {raw_name!r} mixes incompatible bondpad schemes"
            )
        seen_host_keys.add(key)
        counts[base_name] += 1
        chosen_pairs.append((raw_name, target))
        for box in local_boxes:
            placed_boxes.append((inst_idx, trans * box, base_name))

    missing_mandatory = expected_mandatory_keys - seen_host_keys
    if missing_mandatory:
        if def_host_names:
            missing_names = sorted(def_host_names.get(k, str(k)) for k in missing_mandatory)
            detail = ", ".join(missing_names[:5])
            more = f" (+{len(missing_names) - 5} more)" if len(missing_names) > 5 else ""
            raise ValueError(
                "chip_finish: native iFP bondpad placement is missing bondpad(s) on "
                f"expected IO host(s): {detail}{more}"
            )
        raise ValueError(
            "chip_finish: native iFP bondpad placement is incomplete: "
            f"{len(missing_mandatory)} bondable IO cell(s) have no bondpad"
        )

    spacing = round(policy.min_spacing_um / layout.dbu)
    for idx, (inst_idx, box, name) in enumerate(placed_boxes):
        expanded = box.enlarged(spacing, spacing)
        for other_inst_idx, other_box, other_name in placed_boxes[idx + 1 :]:
            if inst_idx == other_inst_idx:
                continue
            if expanded.overlaps(other_box):
                raise ValueError(
                    f"chip_finish: native bondpads {name!r} and {other_name!r} violate "
                    f"{policy.min_spacing_um:g} um footprint spacing"
                )

    def _is_ring_or_bondpad(name: str) -> bool:
        return _is_ring_cell_for_policy(name, policy) or _is_bondpad_cell(
            name, policy.known_masters
        )

    inner_conflicts = _inner_row_conflicts(
        layout, layout, top_cell, chosen_pairs, _is_ring_or_bondpad
    )
    if inner_conflicts:
        shown = "; ".join(inner_conflicts[:3])
        more = f" and {len(inner_conflicts) - 3} more" if len(inner_conflicts) > 3 else ""
        raise ValueError(
            "chip_finish: native inner-row bondpad(s) overlap or crowd final core routing "
            f"geometry ({shown}{more})"
        )

    assert candidate_schemes is not None
    scheme = next(
        (s for s in policy.schemes if s in candidate_schemes),
        sorted(candidate_schemes)[0],
    )
    return scheme, counts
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
