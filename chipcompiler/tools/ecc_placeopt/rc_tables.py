"""PDK-agnostic pre-route OPEN_CAPTAB discovery, temperature inference, and RC provenance."""

import hashlib
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility.json import json_read_strict

from .values import bool_flag, finite_float

_PREROUTE_CAPTAB_SUBDIRS = ("preRoute", "preroute", "pre_route")
_LEGACY_DIRECTIVES = frozenset({"PROCESS_VARIATION", "BASIC_CAP_TABLE", "VERSIONNUMBER"})
_LATE_CAPTAB_CORNER_ORDER = ("cworst", "rcworst", "typical", "typ")
_EARLY_CAPTAB_CORNER_ORDER = ("cbest", "rcworst", "rcbest", "typical", "typ")
_MAX_HEADER_LINES = 256
_MAX_HEADER_BYTES = 65536


@dataclass(frozen=True)
class ResolvedRcTables:
    late_captbl: Path | None
    early_captbl: Path | None
    early_res_captbl: Path | None
    late_temp_c: float | None
    early_temp_c: float | None
    rc_provenance: dict[str, Any]


def _explicit_table(root: Path | None, value: object) -> Path | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        if root is None:
            raise ValueError(f"Relative CapTable {value} requires a PDK root")
        path = root / path
    return path.resolve(strict=True)


def _resolve_rcx_path(workspace: Workspace, raw: object) -> Path | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if path.is_absolute():
        return path
    if workspace.pdk.root is not None:
        return workspace.pdk.root / path
    return workspace.directory / path


def _corner_candidate_paths(workspace: Workspace, corner_cfg: Mapping[str, Any]) -> list[Path]:
    candidates: list[Path] = []
    preroute_path = _resolve_rcx_path(workspace, corner_cfg.get("preroute_captab_file"))
    if preroute_path is not None:
        candidates.append(preroute_path)
    captab_path = _resolve_rcx_path(workspace, corner_cfg.get("captab_file"))
    if captab_path is not None:
        candidates.append(captab_path)
        if captab_path.parent.name.lower() == "signoff":
            for subdir in _PREROUTE_CAPTAB_SUBDIRS:
                candidates.append(captab_path.parent.parent / subdir / captab_path.name)
    return candidates


def is_preroute_captable_file(path: Path) -> bool:
    """Match C++ CapTable3DModel header detection (comment stripping + OPEN_CAPTAB major v1)."""
    if not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            raw = fh.read(_MAX_HEADER_BYTES)
            truncated = os.fstat(fh.fileno()).st_size > len(raw)
    except OSError:
        return False
    lines = raw.splitlines()
    if truncated and lines and not raw.endswith((b"\n", b"\r")):
        lines.pop()
    for raw_line in lines[:_MAX_HEADER_LINES]:
        stripped = raw_line.decode("utf-8", errors="replace").split("#", 1)[0].strip()
        if not stripped:
            continue
        tokens = stripped.split()
        first = tokens[0].upper()
        if first == "FORMAT" and len(tokens) >= 2 and tokens[1].upper() == "OPEN_CAPTAB":
            if len(tokens) >= 3:
                major = tokens[2].split(".", 1)[0]
                return major == "1"
            return True
        if first in _LEGACY_DIRECTIVES:
            return True
    return False


def _resolve_corner_preroute_captab(
    workspace: Workspace, corner_cfg: Mapping[str, Any]
) -> Path | None:
    for candidate in _corner_candidate_paths(workspace, corner_cfg):
        if is_preroute_captable_file(candidate):
            return candidate.resolve()
    return None


def _rcx_corners(workspace: Workspace) -> list[Mapping[str, Any]]:
    rcx_path = workspace.config.get(StepEnum.RCX.value)
    if not rcx_path or not rcx_path.is_file():
        return []
    rcx_cfg = json_read_strict(rcx_path)
    corners = rcx_cfg.get("corners", []) if isinstance(rcx_cfg, Mapping) else []
    if not isinstance(corners, list):
        return []
    return [entry for entry in corners if isinstance(entry, Mapping)]


def _discover_rcx_captables(
    workspace: Workspace, corners: Sequence[Mapping[str, Any]]
) -> tuple[
    tuple[Path, Mapping[str, Any]] | None,
    tuple[Path, Mapping[str, Any]] | None,
]:
    """Auto-discover late and early pre-route CapTables from recognized RCX corners only."""
    by_name: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    for entry in corners:
        resolved = _resolve_corner_preroute_captab(workspace, entry)
        if resolved is None:
            continue
        name_key = str(entry.get("name", "")).strip().lower()
        if name_key and name_key not in by_name:
            by_name[name_key] = (resolved, entry)

    if not by_name:
        return None, None

    late_pick = next((by_name[n] for n in _LATE_CAPTAB_CORNER_ORDER if n in by_name), None)
    early_pick = next((by_name[n] for n in _EARLY_CAPTAB_CORNER_ORDER if n in by_name), None)
    return late_pick, early_pick


def _match_explicit_rcx_corner(
    workspace: Workspace, corners: Sequence[Mapping[str, Any]], table_path: Path
) -> Mapping[str, Any] | None:
    """Match an explicit CapTable path to its exact RCX corner metadata, if declared."""
    target = table_path.resolve()
    for entry in corners:
        for candidate in _corner_candidate_paths(workspace, entry):
            if candidate.exists() and candidate.resolve() == target:
                return entry
    return None


def _parse_corner_temperatures(raw: object) -> list[float]:
    temps: list[float] = []
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val):
            temps.append(val)
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                val = float(item)
                if math.isfinite(val):
                    temps.append(val)
    return temps


def _sta_corner_temperature(groups: Sequence[Mapping[str, Any]], corner: str) -> float | None:
    target = corner.strip().upper()
    for group in groups:
        if str(group.get("corner", "")).strip().upper() != target:
            continue
        temps = _parse_corner_temperatures(group.get("temperature"))
        if temps:
            return temps[0]
    return None


def _provenance(path: Path | None, mode: str) -> dict[str, str]:
    if not path:
        return {"mode": "lef_rc"}
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"mode": mode, "path": str(path), "sha256": digest}


def _resolve_temperatures(
    groups: Sequence[Mapping[str, Any]],
    selected_setup_corner: str | None,
    late: Path | None,
    early: Path | None,
    late_corner_cfg: Mapping[str, Any] | None,
    early_corner_cfg: Mapping[str, Any] | None,
    native: Mapping[str, Any],
) -> tuple[float | None, float | None]:
    late_temp = finite_float(native.get("late_temp_c"), field_name="late_temp_c")
    early_temp = finite_float(native.get("early_temp_c"), field_name="early_temp_c")
    if late is not None and late_temp is None:
        late_temp = _sta_corner_temperature(groups, selected_setup_corner or "MAX")
        if late_temp is None and late_corner_cfg is not None:
            temps = _parse_corner_temperatures(late_corner_cfg.get("temperature"))
            if temps:
                late_temp = max(temps)
        if late_temp is None:
            late_temp = 25.0
    if early is not None and early_temp is None:
        early_temp = _sta_corner_temperature(groups, "MIN")
        if early_temp is None and early_corner_cfg is not None:
            temps = _parse_corner_temperatures(early_corner_cfg.get("temperature"))
            if temps:
                early_temp = min(temps)
        if early_temp is None:
            early_temp = -40.0
    return late_temp, early_temp


def resolve_rc_tables(
    workspace: Workspace,
    groups: Sequence[Mapping[str, Any]],
    selected_setup_corner: str | None,
    native: Mapping[str, Any],
) -> ResolvedRcTables:
    root = workspace.pdk.root
    auto = bool_flag(native.get("auto_captbl", False), field_name="auto_captbl")
    allow_fallback = bool_flag(
        native.get("allow_rc_fallback", False), field_name="allow_rc_fallback"
    )
    raw_late = native.get("captbl") or getattr(workspace.pdk, "captbl", None)
    raw_early_captbl = native.get("early_captbl") or getattr(workspace.pdk, "early_captbl", None)
    raw_early_res_captbl = native.get("early_res_captbl") or getattr(
        workspace.pdk, "early_res_captbl", None
    )
    if raw_early_captbl and raw_early_res_captbl:
        raise ValueError("Choose one of early_captbl and early_res_captbl")
    if raw_early_captbl:
        early_mode = "early_captbl"
        raw_early: object = raw_early_captbl
    elif raw_early_res_captbl:
        early_mode = "early_res_captbl"
        raw_early = raw_early_res_captbl
    else:
        early_mode = native.get("early_mode", "early_res_captbl")
        raw_early = None
    if early_mode not in ("early_captbl", "early_res_captbl"):
        raise ValueError("Invalid PlaceOpt early_mode")

    late = _explicit_table(root, raw_late)
    early = _explicit_table(root, raw_early)
    corners = _rcx_corners(workspace)
    late_corner_cfg = _match_explicit_rcx_corner(workspace, corners, late) if late else None
    early_corner_cfg = _match_explicit_rcx_corner(workspace, corners, early) if early else None

    if auto and (late is None or early is None):
        rcx_late, rcx_early = _discover_rcx_captables(workspace, corners)
        if late is None and rcx_late is not None:
            late, late_corner_cfg = rcx_late
        if early is None and rcx_early is not None:
            early, early_corner_cfg = rcx_early

    if auto and not allow_fallback and (not late or not early):
        raise ValueError(
            "Missing compatible late or early pre-route CapTable from RCX configuration. "
            "Install the PDK OPEN_CAPTAB tables or explicitly set placeopt.allow_rc_fallback."
        )

    late_temp, early_temp = _resolve_temperatures(
        groups,
        selected_setup_corner,
        late,
        early,
        late_corner_cfg,
        early_corner_cfg,
        native,
    )
    return ResolvedRcTables(
        late_captbl=late,
        early_captbl=early if early_mode == "early_captbl" else None,
        early_res_captbl=early if early_mode == "early_res_captbl" else None,
        late_temp_c=late_temp,
        early_temp_c=early_temp,
        rc_provenance={
            "late": _provenance(late, "captbl"),
            "early": _provenance(early, early_mode),
            "allow_rc_fallback": allow_fallback,
        },
    )
