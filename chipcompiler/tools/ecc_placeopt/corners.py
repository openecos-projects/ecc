"""Liberty corner, RCX pre-route CapTable, and routing-layer helpers for ecc-placeopt."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.utility import json_read


def _read_json_optional(path: Path | str | None) -> dict[str, Any]:
    if not path:
        return {}
    resolved = Path(path)
    if not resolved.is_file():
        return {}
    data = json_read(resolved)
    return data if isinstance(data, dict) else {}


def _resolve_pdk_relative(workspace: Workspace, raw: object) -> Path | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if path.is_absolute():
        return path
    pdk_root = getattr(workspace.pdk, "root", None)
    if pdk_root:
        candidate = Path(pdk_root) / path
        if candidate.exists():
            return candidate
        return candidate
    return Path(workspace.directory) / path


def _select_sta_corner_group(
    workspace: Workspace,
    corner: str,
    rc_corner: str = "",
) -> dict[str, Any] | None:
    sta_config = _read_json_optional(workspace.config.get(StepEnum.STA.value))
    groups = sta_config.get("liberty", [])
    if not isinstance(groups, list) or not groups:
        return None
    if not any(isinstance(g, dict) and g.get("corner") == corner for g in groups):
        return None
    selected = select_liberty_group(groups, corner, rc_corner)
    return selected if isinstance(selected, dict) else None


def _group_lib_paths(selected: Mapping[str, Any], corner: str) -> list[Path]:
    paths: list[Path] = []
    for key in ("path", "min_path" if corner == "MIN" else "max_path"):
        entries = selected.get(key, [])
        if isinstance(entries, Sequence) and not isinstance(entries, (str, bytes)):
            for entry in entries:
                if entry:
                    paths.append(Path(entry))
    return paths


def _extra_pdk_override_libs(
    workspace: Workspace,
    typ_paths: Sequence[Path],
) -> list[Path]:
    """Return ``workspace.pdk.libs`` entries not already covered by the STA TYP group."""
    pdk_libs = [Path(path) for path in (workspace.pdk.libs or []) if path]
    if not pdk_libs:
        return []
    seen = {str(p.resolve()) if p.exists() else str(p) for p in typ_paths}
    seen_names = {p.name for p in typ_paths}
    extras: list[Path] = []
    for lib in pdk_libs:
        key = str(lib.resolve()) if lib.exists() else str(lib)
        if key not in seen and lib.name not in seen_names:
            extras.append(lib)
            seen.add(key)
            seen_names.add(lib.name)
    return extras


def _dedup_paths(paths: Sequence[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for path in paths:
        key = str(path.resolve()) if path.exists() else str(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


_SLOW_CELL_LIB_RE = re.compile(r"_ss_v(?P<core>\d+p\d+)_(?P<temp>-?\d+)c_basic_nldm\.lib$")


def _matching_corner_io_view(
    source: Path,
    view: re.Match[str],
    process: str,
    core: Decimal,
    temp: int,
) -> Path | None:
    from chipcompiler.tools.ecc_sizer.liberty import _IO, _volts

    matches: list[Path] = []
    if not source.parent.is_dir():
        return None
    for path in source.parent.glob("*.lib"):
        candidate = _IO.fullmatch(path.name)
        if (
            not candidate
            or candidate["process"] != process
            or candidate["family"] != view["family"]
        ):
            continue
        if (
            int(candidate["temp"].replace("m", "-")) == temp
            and _volts(candidate["core"]) == core
            and _volts(candidate["io"]) * _volts(view["core"]) == _volts(view["io"]) * core
            and path.is_file()
        ):
            matches.append(path)
    return matches[0] if len(matches) == 1 else None


def _setup_corner_preferences(sizer_cfg: Mapping[str, Any]) -> tuple[list[str], str]:
    setup_stage = sizer_cfg.get("setup_stage", {})
    scenario = ""
    if isinstance(setup_stage, Mapping):
        gr_rc = setup_stage.get("global_routing_rc", {})
        if isinstance(gr_rc, Mapping):
            scenario = str(gr_rc.get("corner", "")).strip()
    corner_part, _, rc_corner = scenario.partition("/")
    preferred_corner = corner_part.partition("_")[0].strip()
    corners: list[str] = []
    for candidate in (preferred_corner, "MAX", "TYP"):
        if candidate and candidate not in corners:
            corners.append(candidate)
    return corners, rc_corner.strip()


def _collect_late_libs(workspace: Workspace, sizer_cfg: Mapping[str, Any]) -> list[Path]:
    from chipcompiler.tools.ecc_sizer.liberty import _IO, _volts

    corners, rc_corner = _setup_corner_preferences(sizer_cfg)
    selected_corner: str | None = None
    selected_group: dict[str, Any] | None = None
    for corner in corners:
        group = _select_sta_corner_group(workspace, corner, rc_corner)
        if group is not None and _group_lib_paths(group, corner):
            selected_corner = corner
            selected_group = group
            break
    if selected_group is None or selected_corner is None:
        return _dedup_paths([Path(path) for path in (workspace.pdk.libs or []) if path])

    libs = _group_lib_paths(selected_group, selected_corner)
    covered_paths = _all_sta_liberty_paths(workspace)
    extras = _extra_pdk_override_libs(workspace, covered_paths) if covered_paths else []
    if not extras:
        return _dedup_paths(libs)

    config_variant = getattr(workspace.pdk, "config_variant", "")
    covered_io_families = {m["family"] for p in libs if (m := _IO.fullmatch(p.name))}
    slow_corners = {
        (_volts(m["core"]), int(m["temp"])) for p in libs if (m := _SLOW_CELL_LIB_RE.search(p.name))
    }
    resolved_extras: list[Path] = []
    for extra in extras:
        view = _IO.fullmatch(extra.name)
        if view is not None:
            if view["family"] in covered_io_families:
                continue
            if (
                config_variant == "ics55-v2"
                and selected_corner in ("MAX", "WCL")
                and len(slow_corners) == 1
            ):
                core, temp = next(iter(slow_corners))
                matched = _matching_corner_io_view(extra, view, "ss", core, temp)
                if matched is not None:
                    resolved_extras.append(matched)
                    covered_io_families.add(view["family"])
                    continue
            covered_io_families.add(view["family"])
        resolved_extras.append(extra)
    return _dedup_paths([*libs, *resolved_extras])


def _all_sta_liberty_paths(workspace: Workspace) -> list[Path]:
    sta_config = _read_json_optional(workspace.config.get(StepEnum.STA.value))
    groups = sta_config.get("liberty", [])
    if not isinstance(groups, list):
        return []
    paths: list[Path] = []
    for group in groups:
        if isinstance(group, Mapping):
            corner = str(group.get("corner", ""))
            paths.extend(_group_lib_paths(group, corner))
    return paths


def _collect_early_libs(workspace: Workspace, sizer_cfg: Mapping[str, Any]) -> list[Path]:
    from chipcompiler.tools.ecc_sizer.liberty import _IO, hold_libraries

    hold_stage = sizer_cfg.get("hold_stage", {})
    rc_corner = ""
    if isinstance(hold_stage, Mapping):
        gr_rc = hold_stage.get("global_routing_rc", {})
        if isinstance(gr_rc, Mapping):
            rc_corner = str(gr_rc.get("corner", "")).partition("/")[2]
    selected = _select_sta_corner_group(workspace, "MIN", rc_corner)
    if selected is None:
        return []
    if hasattr(workspace.pdk, "config_variant") and "path" in selected:
        libs = hold_libraries(workspace.pdk, selected)
    else:
        libs = _group_lib_paths(selected, "MIN")
    all_sta_paths = _all_sta_liberty_paths(workspace)
    if all_sta_paths:
        for extra in _extra_pdk_override_libs(workspace, all_sta_paths):
            # Dual-supply IO libs are already resolved by hold_libraries(); pass
            # through remaining macro/PLL override libs so OpenSTA has models.
            if not _IO.fullmatch(extra.name):
                libs.append(extra)
    return _dedup_paths(libs)


def _extract_route_layers(
    workspace: Workspace, sizer_cfg: Mapping[str, Any]
) -> tuple[str | None, str | None]:
    min_layer = sizer_cfg.get("min_route_layer")
    max_layer = sizer_cfg.get("max_route_layer")
    routing_cfg = _read_json_optional(workspace.config.get(StepEnum.ROUTING.value))
    rt_section = routing_cfg.get("RT", {})
    if isinstance(rt_section, Mapping):
        if not min_layer:
            min_layer = rt_section.get("-bottom_routing_layer")
        if not max_layer:
            max_layer = rt_section.get("-top_routing_layer")
    return (
        str(min_layer).strip() if min_layer else None,
        str(max_layer).strip() if max_layer else None,
    )


def _finite_float(value: object, *, field_name: str) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"ecc-placeopt {field_name} must be numeric, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"ecc-placeopt {field_name} must be finite, got {value!r}")
    return parsed


def _positive_int(value: object, *, field_name: str) -> int | None:
    if value is None or value == "":
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"ecc-placeopt {field_name} must be an integer, got {value!r}") from exc
    if parsed <= 0:
        raise ValueError(f"ecc-placeopt {field_name} must be positive, got {value!r}")
    return parsed


_OPEN_CAPTAB_HEADER_RE = re.compile(r"^\s*FORMAT\s+OPEN_CAPTAB\b")
_LEGACY_CAPTAB_MARKERS = ("PROCESS_VARIATION", "BASIC_CAP_TABLE")
_PREROUTE_CAPTAB_SUBDIRS = ("preRoute", "preroute", "pre_route")
_LATE_CAPTAB_CORNER_ORDER = ("cworst", "rcworst", "typical", "typ")
_EARLY_CAPTAB_CORNER_ORDER = ("cbest", "rcworst", "rcbest", "typical", "typ")


def _is_preroute_captable_file(path: Path) -> bool:
    """Return True if ``path`` exists and its header declares a pre-route CapTable format."""
    if not path.is_file():
        return False
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(16):
                line = fh.readline()
                if not line:
                    break
                if _OPEN_CAPTAB_HEADER_RE.match(line) or any(
                    marker in line for marker in _LEGACY_CAPTAB_MARKERS
                ):
                    return True
    except OSError:
        return False
    return False


def _resolve_corner_preroute_captab(
    workspace: Workspace, corner_cfg: Mapping[str, Any]
) -> Path | None:
    """Resolve a pre-route CapTable (OPEN_CAPTAB 1.0 or legacy .captbl) for one RCX corner."""
    candidates: list[Path] = []
    preroute_path = _resolve_pdk_relative(workspace, corner_cfg.get("preroute_captab_file"))
    if preroute_path is not None:
        candidates.append(preroute_path)
    captab_path = _resolve_pdk_relative(workspace, corner_cfg.get("captab_file"))
    if captab_path is not None:
        candidates.append(captab_path)
        if captab_path.parent.name.lower() == "signoff":
            for subdir in _PREROUTE_CAPTAB_SUBDIRS:
                candidates.append(captab_path.parent.parent / subdir / captab_path.name)
    for candidate in candidates:
        if _is_preroute_captable_file(candidate):
            return candidate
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


def _sta_corner_temperature(workspace: Workspace, corner: str) -> float | None:
    sta_cfg = _read_json_optional(workspace.config.get(StepEnum.STA.value))
    groups = sta_cfg.get("liberty", [])
    if not isinstance(groups, list):
        return None
    target = corner.strip().upper()
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        if str(group.get("corner", "")).strip().upper() != target:
            continue
        temps = _parse_corner_temperatures(group.get("temperature"))
        if temps:
            return temps[0]
    return None


def _discover_rcx_captables(
    workspace: Workspace,
) -> tuple[
    tuple[Path, Mapping[str, Any]] | None,
    tuple[Path, Mapping[str, Any]] | None,
]:
    """Auto-discover late and early pre-route CapTables from ``rcx_ecc.json``."""
    rcx_cfg = _read_json_optional(workspace.config.get(StepEnum.RCX.value))
    corners = rcx_cfg.get("corners", [])
    if not isinstance(corners, list):
        return None, None

    by_name: dict[str, tuple[Path, Mapping[str, Any]]] = {}
    ordered: list[tuple[Path, Mapping[str, Any]]] = []
    for entry in corners:
        if not isinstance(entry, Mapping):
            continue
        resolved = _resolve_corner_preroute_captab(workspace, entry)
        if resolved is None:
            continue
        pair = (resolved, entry)
        ordered.append(pair)
        name_key = str(entry.get("name", "")).strip().lower()
        if name_key and name_key not in by_name:
            by_name[name_key] = pair

    if not ordered:
        return None, None

    late_pick: tuple[Path, Mapping[str, Any]] | None = None
    for name in _LATE_CAPTAB_CORNER_ORDER:
        if name in by_name:
            late_pick = by_name[name]
            break
    if late_pick is None:
        late_pick = ordered[0]

    early_pick: tuple[Path, Mapping[str, Any]] | None = None
    for name in _EARLY_CAPTAB_CORNER_ORDER:
        if name in by_name:
            early_pick = by_name[name]
            break
    if early_pick is None:
        early_pick = late_pick

    return late_pick, early_pick


def _extract_captbl_fields(
    workspace: Workspace, sizer_cfg: Mapping[str, Any]
) -> tuple[Path | None, Path | None, Path | None, float | None, float | None]:
    pdk_captbl = getattr(workspace.pdk, "captbl", None)
    pdk_early_res_captbl = getattr(workspace.pdk, "early_res_captbl", None)
    pdk_early_captbl = getattr(workspace.pdk, "early_captbl", None)

    late_captbl = _resolve_pdk_relative(workspace, sizer_cfg.get("captbl") or pdk_captbl)
    early_res_captbl = _resolve_pdk_relative(
        workspace, sizer_cfg.get("early_res_captbl") or pdk_early_res_captbl
    )
    early_captbl = _resolve_pdk_relative(
        workspace, sizer_cfg.get("early_captbl") or pdk_early_captbl
    )
    late_temp = _finite_float(sizer_cfg.get("late_temp_c"), field_name="late_temp_c")
    early_temp = _finite_float(sizer_cfg.get("early_temp_c"), field_name="early_temp_c")

    rcx_late: tuple[Path, Mapping[str, Any]] | None = None
    rcx_early: tuple[Path, Mapping[str, Any]] | None = None
    if (
        late_captbl is None
        or (early_res_captbl is None and early_captbl is None)
        or late_temp is None
        or early_temp is None
    ):
        rcx_late, rcx_early = _discover_rcx_captables(workspace)

    if late_captbl is None and rcx_late is not None:
        late_captbl = rcx_late[0]
    if early_res_captbl is None and early_captbl is None and rcx_early is not None:
        early_res_captbl = rcx_early[0]

    has_any_captbl = (
        late_captbl is not None or early_res_captbl is not None or early_captbl is not None
    )
    if has_any_captbl:
        if late_temp is None:
            late_temp = _sta_corner_temperature(workspace, "MAX")
        if late_temp is None and rcx_late is not None:
            rcx_late_temps = _parse_corner_temperatures(rcx_late[1].get("temperature"))
            if rcx_late_temps:
                late_temp = max(rcx_late_temps)
        if late_temp is None:
            late_temp = 25.0

        if early_temp is None:
            early_temp = _sta_corner_temperature(workspace, "MIN")
        if early_temp is None and rcx_early is not None:
            rcx_early_temps = _parse_corner_temperatures(rcx_early[1].get("temperature"))
            if rcx_early_temps:
                early_temp = min(rcx_early_temps)
        if early_temp is None:
            early_temp = -40.0

    return (late_captbl, early_res_captbl, early_captbl, late_temp, early_temp)


def _extract_dont_use(sizer_cfg: Mapping[str, Any]) -> list[str]:
    raw = sizer_cfg.get("dont_use", [])
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if isinstance(raw, Sequence):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []
