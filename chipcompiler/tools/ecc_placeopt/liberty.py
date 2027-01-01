"""Multi-corner PlaceOpt Liberty selection, IO view matching, and macro override resolution."""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from chipcompiler.data.pdk.model import PDK
from chipcompiler.data.pdk.profile_catalog import _TIERS, require_installed_liberty
from chipcompiler.data.tool.sizer_rc import (
    hold_rc_mode,
    placement_wire_rc,
    validate_global_routing_rc,
)
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.utility.json import JsonReadError, json_read_strict

from .values import corner_temperatures

_IO = re.compile(
    r"(?P<family>.+)_(?P<process>tt|ss|ff)_v(?P<core>\d+p\d+)_v(?P<io>\d+p\d+)"
    r"_(?P<temp>m?\d+)c_nldm\.lib"
)
_FAST_CELL = re.compile(r"_ff_v(?P<core>\d+p\d+)_(?P<temp>-?\d+)c_basic_(?:nldm|ccs)\.lib$")
_SLOW_CELL = re.compile(r"_ss_v(?P<core>\d+p\d+)_(?P<temp>-?\d+)c_basic_(?:nldm|ccs)\.lib$")
_STD_CELL = re.compile(r"_(?:ss|tt|ff)_v\d+p\d+_-?\d+c_basic_(?:nldm|ccs)\.lib$")
_LIBERTY_CELL_RE = re.compile(r"\bcell\s*\(\s*\"?([A-Za-z0-9_.$:-]+)\"?\s*\)\s*\{")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")


def _volts(token: str) -> Decimal:
    return Decimal(token.replace("p", "."))


def _path_key(path: Path) -> str:
    return str(path.resolve()) if path.exists() else str(path)


def dedup_paths(paths: Sequence[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for path in paths:
        key = _path_key(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def _candidate_paths(path: Path) -> tuple[Path, ...]:
    if path.exists() or path.is_symlink():
        resolved = path.resolve()
        if resolved != path:
            return path, resolved
    return (path,)


def _io_match(path: Path) -> tuple[Path, re.Match[str]] | None:
    for candidate in _candidate_paths(path):
        if match := _IO.fullmatch(candidate.name):
            return candidate, match
    return None


def _cell_corners(paths: Sequence[Path], pattern: re.Pattern[str]) -> set[tuple[Decimal, int]]:
    return {
        (_volts(match["core"]), int(match["temp"]))
        for path in paths
        for candidate in _candidate_paths(path)
        if (match := pattern.search(candidate.name))
    }


def _is_std_cell_lib(path: Path) -> bool:
    """Identify PDK standard-cell libraries so they never leak across PVT corners."""
    return any(
        p.name in _TIERS or _STD_CELL.search(p.name) is not None or "STD_cell" in p.parts
        for p in _candidate_paths(path)
    )


def _find_matching_io_views(
    source: Path, view: re.Match[str], process: str, core: Decimal, temp: int
) -> list[Path]:
    # The two rails scale together across ICS55 v2 corners. Compare ratios
    # exactly to distinguish IO voltage domains sharing the same core rail.
    if not source.parent.is_dir():
        return []
    matches: list[Path] = []
    for path in sorted(source.parent.glob("*.lib")):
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
    return matches


def _io_additions(
    pdk: PDK,
    base: list[Path],
    corner: str,
    *,
    stage: Literal["setup", "hold"],
    early: Sequence[Path] = (),
) -> list[Path]:
    """Resolve missing families against just this STA group, including explicit early views."""
    strict = pdk.config_variant == "ics55-v2" and (stage == "hold" or corner in ("MAX", "WCL"))
    if stage == "hold" and not strict:
        return []
    covered = {io[1]["family"] for p in (*base, *early) if (io := _io_match(p))}
    process, pattern = ("FF", _FAST_CELL) if stage == "hold" else ("SS", _SLOW_CELL)
    corners = _cell_corners(base, pattern) if strict else set()
    additions = []
    for lib in pdk.libs:
        io = _io_match(lib)
        if io is None:
            continue
        source, view = io
        if view["family"] in covered:
            continue
        covered.add(view["family"])
        if not strict:
            additions.append(lib)
            continue
        guidance = f"Configure the IO model in sta.liberty {corner} path."
        if len(corners) != 1:
            raise ValueError(
                f"Cannot infer a unique PlaceOpt {stage} {process} corner for {source}. {guidance}"
            )
        core, temp = next(iter(corners))
        matches = _find_matching_io_views(source, view, process.lower(), core, temp)
        if len(matches) != 1:
            raise ValueError(
                f"PlaceOpt {stage} found {len(matches)} matching {process} IO libraries "
                f"for {source} at {core} V core, {temp} C. {guidance}"
            )
        additions.append(matches[0])
    return additions


def hold_libraries(pdk: PDK, group: dict) -> list[Path]:
    """Respect the selected STA group and load explicit early models last."""
    base = [Path(path) for path in group["path"]]
    early = [Path(path) for path in group.get("min_path", [])]
    return [*base, *_io_additions(pdk, base, "MIN", stage="hold", early=early), *early]


def liberty_groups(workspace: Workspace) -> list[dict]:
    path = workspace.config.get(StepEnum.STA.value)
    if not path or not path.is_file():
        return []
    data = json_read_strict(path)
    groups = data.get("liberty", []) if isinstance(data, Mapping) else []
    return [g for g in groups if isinstance(g, dict)] if isinstance(groups, list) else []


def _group_paths(group: Mapping[str, Any], *, include_min: bool) -> list[Path]:
    keys = ("path", "min_path") if include_min else ("path",)
    paths: list[Path] = []
    for key in keys:
        entries = group.get(key, [])
        if isinstance(entries, Sequence) and not isinstance(entries, (str, bytes)):
            for entry in entries:
                if entry:
                    paths.append(Path(entry))
    return paths


def _all_sta_liberty_paths(groups: Sequence[Mapping[str, Any]]) -> list[Path]:
    paths: list[Path] = []
    for group in groups:
        paths.extend(_group_paths(group, include_min=True))
    return paths


def _is_covered_harden_alias(candidate: Path, selected_keys: set[str]) -> bool:
    """Detect a default ``<macro>_harden.lib`` alias whose corner model is already selected."""
    manifest_path = candidate.parent / "timing_models" / "manifest.json"
    if not manifest_path.is_file():
        return False
    try:
        manifest = json_read_strict(manifest_path)
    except (OSError, JsonReadError):
        return False
    models = manifest.get("models") if isinstance(manifest, Mapping) else None
    if not isinstance(models, list):
        return False
    declared = [
        manifest_path.parent / rel
        for entry in models
        if isinstance(entry, Mapping)
        for key in ("path", "min_path")
        if isinstance(rel := entry.get(key), str) and rel
    ]
    selected = [path for path in declared if _path_key(path) in selected_keys]
    if not selected:
        return False
    if candidate.is_file() and any(p.is_file() and candidate.samefile(p) for p in declared):
        return True
    stem = candidate.stem
    base = stem.removesuffix("_harden")
    for model in selected:
        model_stem = model.stem.removesuffix("_min")
        if model_stem in (stem, base) or (stem != base and model_stem.startswith(f"{base}_")):
            return True
    return False


def _declared_liberty_cells(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    cleaned = _LINE_COMMENT_RE.sub("", _BLOCK_COMMENT_RE.sub("", raw))
    return set(_LIBERTY_CELL_RE.findall(cleaned))


def _supplemental_macro_overrides(
    pdk_libs: Sequence[Path],
    all_sta_paths: Sequence[Path],
    selected_paths: Sequence[Path],
) -> list[Path]:
    """Return non-IO, non-std-cell macro/PLL overrides not already modeled by STA."""
    sta_keys = {_path_key(p) for p in all_sta_paths}
    selected_keys = {_path_key(p) for p in selected_paths}
    candidates: list[Path] = []
    for lib in pdk_libs:
        if not lib or _io_match(lib) or _is_std_cell_lib(lib):
            continue
        if _path_key(lib) in sta_keys:
            continue
        candidates.append(lib)
    if not candidates:
        return []
    # Check cell-name overlap only when genuine candidates exist so regular runs
    # never parse large standard-cell Liberty files unnecessarily.
    selected_macro_cells: set[str] = set()
    for path in selected_paths:
        if not _io_match(path) and not _is_std_cell_lib(path):
            selected_macro_cells.update(_declared_liberty_cells(path))
    filtered: list[Path] = []
    for candidate in candidates:
        candidate_cells = _declared_liberty_cells(candidate)
        if overlap := candidate_cells & selected_macro_cells:
            if uncovered := candidate_cells - selected_macro_cells:
                raise ValueError(
                    f"Supplemental Liberty {candidate} partially overlaps selected STA cells "
                    f"{sorted(overlap)} while also defining uncovered cells {sorted(uncovered)}. "
                    "Split the library or configure corner-specific models in sta.liberty."
                )
            continue
        if _is_covered_harden_alias(candidate, selected_keys):
            if candidate_cells:
                raise ValueError(
                    f"Manifest alias {candidate} defines uncovered cells {sorted(candidate_cells)} "
                    "with no overlap with selected STA cells. Check timing_models/manifest.json "
                    "or configure corner-specific models in sta.liberty."
                )
            continue
        filtered.append(candidate)
    return dedup_paths(filtered)


def setup_corner_preferences(config: Mapping[str, Any]) -> tuple[list[str], str]:
    setup_stage = config.get("setup_stage", {})
    scenario = ""
    if isinstance(setup_stage, Mapping):
        gr_rc = setup_stage.get("global_routing_rc", {})
        if isinstance(gr_rc, Mapping):
            scenario = str(gr_rc.get("corner", "")).strip()
    corner_part, _, rc_corner = scenario.partition("/")
    preferred_corner = corner_part.partition("_")[0].strip()
    corners: list[str] = []
    for candidate in (preferred_corner, "MAX", "WCL", "TYP"):
        if candidate and candidate not in corners:
            corners.append(candidate)
    return corners, rc_corner.strip()


def _setup_corner_libs(
    pdk: PDK, groups: list[dict], corner: str, rc_corner: str
) -> tuple[list[Path], dict | None]:
    if not any(group.get("corner") == corner for group in groups):
        return [], None
    group = select_liberty_group(groups, corner, rc_corner)
    if group is None or not (libs := _group_paths(group, include_min=False)):
        return [], None
    io_additions = _io_additions(pdk, libs, corner, stage="setup")
    macro_overrides = _supplemental_macro_overrides(pdk.libs, _all_sta_liberty_paths(groups), libs)
    return dedup_paths([*libs, *io_additions, *macro_overrides]), group


def select_setup_libs(
    workspace: Workspace, groups: list[dict], config: Mapping[str, Any]
) -> tuple[list[Path], str | None]:
    corners, rc_corner = setup_corner_preferences(config)
    for corner in corners:
        libs, _ = _setup_corner_libs(workspace.pdk, groups, corner, rc_corner)
        if libs:
            return libs, corner
    return dedup_paths([Path(path) for path in workspace.pdk.libs if path]), None


def select_secondary_setup_libs(
    workspace: Workspace,
    groups: list[dict],
    primary_corner: str | None,
    config: Mapping[str, Any],
) -> tuple[list[Path], float | None, str]:
    if (primary_corner or "").strip().upper() != "MAX":
        return [], None, ""
    _, rc_corner = setup_corner_preferences(config)
    libs, group = _setup_corner_libs(workspace.pdk, groups, "WCL", rc_corner)
    if group is None:
        return [], None, ""
    temps = corner_temperatures(group.get("temperature"))
    return libs, temps[0] if temps else -40.0, str(group.get("rc_corner") or "").strip()


def select_min_libs(workspace: Workspace, groups: list[dict], config: dict) -> list[Path]:
    if not any(group.get("corner") == "MIN" for group in groups):
        return []
    hold = config.get("hold_stage", config)
    if not isinstance(hold, dict):
        raise ValueError("optimization hold_stage must be an object")
    if hold_rc_mode(hold) == "global_routing":
        rc = hold.get("global_routing_rc")
        scenario = validate_global_routing_rc(rc, stage="hold_stage")[0] if rc else ""
    else:
        wire = placement_wire_rc(hold)
        scenario = wire[0] if wire else ""
    group = select_liberty_group(groups, "MIN", scenario.partition("/")[2])
    if group is None:
        raise ValueError(f"No STA Liberty group for PlaceOpt hold corner {scenario or 'MIN'}")
    paths = hold_libraries(workspace.pdk, group)
    all_sta_paths = _all_sta_liberty_paths(groups)
    macro_overrides = _supplemental_macro_overrides(workspace.pdk.libs, all_sta_paths, paths)
    deduped = dedup_paths([*paths, *macro_overrides])
    require_installed_liberty(deduped)
    return deduped
