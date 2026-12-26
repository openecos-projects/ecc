"""Step construction, CLI flag assembly, and configuration plumbing for ecc-placeopt."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from chipcompiler.data import EccStep, SkippableStepEnum, StepEnum, ToolName, Workspace
from chipcompiler.data.step import new_step_directory
from chipcompiler.data.step_parameters import step_parameter_view
from chipcompiler.data.workspace.parameters import apply_dreamplace_overrides
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.tools.ecc import builder as ecc_builder
from chipcompiler.tools.ecc.timing_constraints import step_tcl_path
from chipcompiler.tools.subflow import SubFlow, stage_template
from chipcompiler.utility import json_read, json_read_strict, json_write
from chipcompiler.utility.path import require_path

__all__ = [
    "PLACEOPT_CMD_MANIFEST_NAME",
    "PLACEOPT_TELEMETRY_NAME",
    "PlaceOptModeSpec",
    "PlaceOptSubFlow",
    "build_placeopt_argv",
    "build_step",
    "build_step_config",
    "build_step_space",
    "deferred_step",
    "placeopt_cmd_manifest_path",
    "placeopt_dp_config_path",
    "placeopt_macro_ppa_path",
    "placeopt_macro_tcl_path",
    "placeopt_staging_def",
    "placeopt_staging_verilog",
    "placeopt_telemetry_path",
    "prepare_native_dreamplace_config",
    "resolve_placeopt_mode",
    "resolve_step_mode",
    "step_shape",
]

PLACEOPT_CMD_MANIFEST_NAME = "placeopt_cmd.json"
PLACEOPT_DP_CONFIG_NAME = "dreamplace_placeopt.json"
PLACEOPT_TELEMETRY_NAME = "telemetry.json"
PLACEOPT_STAGING_DEF_NAME = "placeopt_output.def"
PLACEOPT_STAGING_VERILOG_NAME = "placeopt_output.v"
PLACEOPT_MACRO_TCL_NAME = "macro_location.tcl"
PLACEOPT_MACRO_PPA_NAME = "macro_ppa.json"

_VALID_DR_MODES = frozenset({"fresh", "resident", "verified-native-gr"})
_DR_MODE_ALIASES = {"verified_native_gr": "verified-native-gr"}
_VALID_STA_BACKENDS = frozenset({"opensta", "ista_inc", "ista"})


@dataclass(frozen=True)
class PlaceOptModeSpec:
    """Resolved ``ecc-placeopt`` CLI execution mode for one ``ecc`` step."""

    mode: str
    resume_from: str | None = None
    stop_after: str | None = None
    needs_sta: bool = True
    needs_cts_config: bool = False
    needs_rt_config: bool = False
    needs_dp_config: bool = True
    needs_sizer_config: bool = True
    writes_verilog: bool = True


_STEP_MODE_SPECS: Mapping[str, PlaceOptModeSpec] = {
    "unified_flow": PlaceOptModeSpec(
        mode="unified_flow",
        needs_sta=True,
        needs_cts_config=True,
        needs_rt_config=True,
        needs_dp_config=True,
        needs_sizer_config=True,
        writes_verilog=True,
    ),
    ToolName.PLACEOPT.value: PlaceOptModeSpec(
        mode="unified_flow",
        needs_sta=True,
        needs_cts_config=True,
        needs_rt_config=True,
        needs_dp_config=True,
        needs_sizer_config=True,
        writes_verilog=True,
    ),
    StepEnum.MACRO_PLACEMENT.value: PlaceOptModeSpec(
        mode="macro_placement",
        needs_sta=False,
        needs_dp_config=True,
        needs_sizer_config=False,
        writes_verilog=False,
    ),
    StepEnum.PREPLACE.value: PlaceOptModeSpec(
        mode="unified_flow",
        stop_after="preplace",
        needs_sta=True,
        needs_dp_config=False,
        needs_sizer_config=True,
        writes_verilog=True,
    ),
    StepEnum.PLACEMENT.value: PlaceOptModeSpec(
        mode="place_opt_unified",
        needs_sta=True,
        needs_rt_config=True,
        needs_dp_config=True,
        needs_sizer_config=True,
        writes_verilog=True,
    ),
    StepEnum.DIFF_SIZING.value: PlaceOptModeSpec(
        mode="diff_sizing",
        needs_sta=True,
        needs_dp_config=True,
        needs_sizer_config=True,
        writes_verilog=True,
    ),
    SkippableStepEnum.DIFF_OPT.value: PlaceOptModeSpec(
        mode="diff_opt",
        needs_sta=True,
        needs_dp_config=True,
        needs_sizer_config=True,
        writes_verilog=True,
    ),
    StepEnum.CTS.value: PlaceOptModeSpec(
        mode="ccopt_unified",
        needs_sta=True,
        needs_cts_config=True,
        needs_dp_config=False,
        needs_sizer_config=True,
        writes_verilog=True,
    ),
    StepEnum.LEGALIZATION.value: PlaceOptModeSpec(
        mode="legalization",
        needs_sta=False,
        needs_dp_config=True,
        needs_sizer_config=False,
        writes_verilog=False,
    ),
    SkippableStepEnum.TIMING_OPT.value: PlaceOptModeSpec(
        mode="route_opt_unified",
        resume_from="global_route",
        stop_after="post_gr",
        needs_sta=True,
        needs_cts_config=False,
        needs_rt_config=True,
        needs_dp_config=False,
        needs_sizer_config=True,
        writes_verilog=True,
    ),
    StepEnum.ROUTING.value: PlaceOptModeSpec(
        mode="route_opt_unified",
        needs_sta=True,
        needs_cts_config=False,
        needs_rt_config=True,
        needs_dp_config=False,
        needs_sizer_config=True,
        writes_verilog=True,
    ),
}


def resolve_placeopt_mode(
    step_name: str,
    *,
    explicit_mode: str | None = None,
) -> PlaceOptModeSpec:
    """Map an ``ecc`` step name (or explicit override) to its CLI mode spec."""
    if explicit_mode:
        cleaned = explicit_mode.strip()
        if cleaned in _STEP_MODE_SPECS:
            return _STEP_MODE_SPECS[cleaned]
        return PlaceOptModeSpec(
            mode=cleaned,
            needs_sta=cleaned not in {"legalization", "macro_placement"},
            needs_cts_config=cleaned in {"unified_flow", "ccopt_unified"},
            needs_rt_config=cleaned in {"unified_flow", "route_opt_unified"},
            needs_dp_config=cleaned
            in {
                "unified_flow",
                "place_opt_unified",
                "placement",
                "legalization",
                "macro_placement",
            },
            needs_sizer_config=cleaned not in {"legalization", "macro_placement"},
            writes_verilog=cleaned not in {"legalization", "macro_placement"},
        )
    return _STEP_MODE_SPECS.get(step_name, _STEP_MODE_SPECS["unified_flow"])


class PlaceOptSubFlow(SubFlow):
    """Two-stage sub-flow (execute binary, publish artifacts) for ecc-placeopt steps."""

    def stages(self) -> tuple[str, ...]:
        return ("run placeopt", "save data")

    def build_sub_flow(self) -> list[dict[str, Any]]:
        self.workspace_step.subflow.steps = [stage_template(name) for name in self.stages()]
        self.save()
        return self.workspace_step.subflow.steps

    def reset_stages(self) -> list[dict[str, Any]]:
        self.workspace_step.subflow.steps = [stage_template(name) for name in self.stages()]
        self.save()
        return self.workspace_step.subflow.steps


def step_shape(
    workspace: Workspace,
    step_name: str,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    *,
    step_directory: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Canonical ``ecc_placeopt`` step directory and default output paths."""
    directory = step_directory or Path(workspace.directory) / new_step_directory(
        step_name, ToolName.PLACEOPT.value
    )
    if output_def is None:
        output_def = directory / "output" / f"{workspace.design.name}_{step_name}.def.gz"
    if output_verilog is None:
        output_verilog = directory / "output" / f"{workspace.design.name}_{step_name}.v.gz"
    return directory, output_def, output_verilog


def deferred_step(
    workspace: Workspace,
    step_name: str,
    input_def: Path | None,
    input_verilog: Path | None,
    input_db: Path | str | None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    *,
    step_directory: Path | None = None,
) -> EccStep:
    """Path-only ``ecc_placeopt`` step for deferred creation."""
    directory, output_def, output_verilog = step_shape(
        workspace, step_name, output_def, output_verilog, step_directory=step_directory
    )
    return ecc_builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=input_def,
        input_verilog=input_verilog,
        input_db=input_db,
        output_def=output_def,
        output_verilog=output_verilog,
        tool=ToolName.PLACEOPT.value,
        step_directory=directory,
    )


def build_step(
    workspace: Workspace,
    step_name: str,
    input_def: Path | None,
    input_verilog: Path | None,
    input_db: Path | str | None = None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    output_gds: Path | None = None,
    *,
    step_directory: Path | None = None,
    input_gds: Path | None = None,
) -> EccStep:
    directory, output_def, output_verilog = step_shape(
        workspace, step_name, output_def, output_verilog, step_directory=step_directory
    )
    step = ecc_builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=input_def,
        input_verilog=input_verilog,
        input_db=input_db,
        output_def=output_def,
        output_verilog=output_verilog,
        output_gds=output_gds,
        tool=ToolName.PLACEOPT.value,
        step_directory=directory,
        input_gds=input_gds,
    )
    script_dir = step.script.dir or directory / "script"
    step.script.main = script_dir / PLACEOPT_CMD_MANIFEST_NAME
    step.report.step = (step.report.dir or directory / "report") / PLACEOPT_TELEMETRY_NAME
    step.output.db = None
    return step


def build_step_space(step: EccStep) -> None:
    ecc_builder.build_step_space(step)
    workdir = _step_workdir(step)
    workdir.mkdir(parents=True, exist_ok=True)


def _step_workdir(step: EccStep) -> Path:
    workdir = step.data.workdir_for(step.name)
    if workdir is not None:
        return Path(workdir)
    if step.data.dir is not None:
        return Path(step.data.dir) / "placeopt"
    return require_path(step.directory, "placeopt step directory") / "data" / "placeopt"


def placeopt_cmd_manifest_path(step: EccStep) -> Path:
    if step.script.main is not None:
        return Path(step.script.main)
    script_dir = require_path(step.script.dir, "placeopt script directory")
    return script_dir / PLACEOPT_CMD_MANIFEST_NAME


def placeopt_dp_config_path(step: EccStep) -> Path:
    script_dir = step.script.dir or (
        require_path(step.directory, "placeopt step directory") / "script"
    )
    return Path(script_dir) / PLACEOPT_DP_CONFIG_NAME


def placeopt_telemetry_path(step: EccStep) -> Path:
    if step.report.step is not None:
        return Path(step.report.step)
    report_dir = require_path(step.report.dir, "placeopt report directory")
    return report_dir / PLACEOPT_TELEMETRY_NAME


def placeopt_staging_def(step: EccStep) -> Path:
    return _step_workdir(step) / PLACEOPT_STAGING_DEF_NAME


def placeopt_staging_verilog(step: EccStep) -> Path:
    return _step_workdir(step) / PLACEOPT_STAGING_VERILOG_NAME


def placeopt_macro_tcl_path(step: EccStep) -> Path:
    output_dir = require_path(step.output.dir, "placeopt output directory")
    return output_dir / PLACEOPT_MACRO_TCL_NAME


def placeopt_macro_ppa_path(step: EccStep) -> Path:
    report_dir = require_path(step.report.dir, "placeopt report directory")
    return report_dir / PLACEOPT_MACRO_PPA_NAME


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


def resolve_step_mode(
    workspace: Workspace,
    step: EccStep,
    *,
    explicit_mode: str | None = None,
) -> PlaceOptModeSpec:
    """Resolve the single effective ``PlaceOptModeSpec`` shared by builder, manifest, and runner."""
    sizer_cfg = _read_json_optional(workspace.config.get("sizer"))
    placeopt_cfg = sizer_cfg.get("placeopt", {})
    if not isinstance(placeopt_cfg, Mapping):
        placeopt_cfg = {}
    mode_override = explicit_mode or (
        str(placeopt_cfg["mode"]).strip() if placeopt_cfg.get("mode") else None
    )
    return resolve_placeopt_mode(step.name, explicit_mode=mode_override)


def _normalize_native_dreamplace_dict(
    raw: Mapping[str, Any],
    spec: PlaceOptModeSpec,
) -> dict[str, Any]:
    """Normalize a workspace DreamPlace JSON baseline for native ``ecc-placeopt`` loading.

    Raw ``ecc`` defaults (e.g. ``dreamplace_ecc.json``) carry legacy Python-resolver
    sentinels (``timing_surrogate_mode="auto"``, ``sizing_parameterization="logits"``,
    ``buffering_candidate_strategy="continuous"``, ``joint_segment_virtual_density_enabled=0``)
    that native ``config_loader`` / ``flow_config`` reject when marked explicit.
    """
    params = dict(raw)

    # Always resolve unsupported "auto" sentinel for timing_surrogate_mode.
    surrogate = str(params.get("timing_surrogate_mode", "") or "").strip().lower()
    if surrogate in {"", "auto"}:
        params["timing_surrogate_mode"] = "lut_only"

    if spec.mode in {"unified_flow", "place_opt_unified", "placement"}:
        params.setdefault("flow_kind", "placement")
        timing_opt_on = params.get("timing_opt_enabled", 0)
        if str(timing_opt_on).strip().lower() not in {"0", "false", "off", "no", ""}:
            if str(params.get("sizing_parameterization", "logits")).strip().lower() == "logits":
                params["sizing_parameterization"] = "real_size"
            if (
                str(params.get("buffering_candidate_strategy", "continuous")).strip().lower()
                == "continuous"
            ):
                params["buffering_candidate_strategy"] = "discrete_net_gradient"
            if not params.get("joint_segment_virtual_density_enabled"):
                params["joint_segment_virtual_density_enabled"] = 1
    elif spec.mode == "diff_sizing":
        params["flow_kind"] = "sizing"
        params["placement_sizing_mode"] = "size_only"
        params["sizing_parameterization"] = "real_size"
        params["timing_opt_enabled"] = 0
        params["with_sta"] = 1
        params["timing_action_gradient_mode"] = "lut_action"
        params["diff_sizing_continuous_steps"] = 0
        if params.get("diff_sizing_optimization_flows") is None:
            params["diff_sizing_optimization_flows"] = [
                ["quad", 50, {"wns": 500.0, "tns": 5.0, "cap": 1.0, "slew": 1.0}, 1.0]
            ]
    elif spec.mode == "diff_opt":
        params["flow_kind"] = "placement"
        params["with_sta"] = 1
        if str(params.get("sizing_parameterization", "logits")).strip().lower() == "logits":
            params["sizing_parameterization"] = "real_size"
        if (
            str(params.get("buffering_candidate_strategy", "continuous")).strip().lower()
            == "continuous"
        ):
            params["buffering_candidate_strategy"] = "discrete_net_gradient"
        if not params.get("joint_segment_virtual_density_enabled"):
            params["joint_segment_virtual_density_enabled"] = 1
    elif spec.mode in {"macro_placement", "legalization"}:
        params["with_sta"] = 0
        params["timing_opt_enabled"] = 0
        params["diff_timing_driven_placement"] = 0
        params["differentiable_timing_obj"] = 0
        params["timing_eval_flag"] = 0
        params["timing_placement_carrier"] = "direct_loss"

    return params


def _workspace_parameter_data(workspace: Workspace) -> dict[str, Any]:
    params_obj = getattr(workspace, "parameters", None)
    if params_obj is None:
        return {}
    param_path = getattr(params_obj, "path", None)
    if param_path and Path(param_path).is_file():
        if str(param_path).endswith(".toml"):
            from chipcompiler.data.parameter import load_parameter

            loaded = load_parameter(Path(param_path)).data
            return dict(loaded) if isinstance(loaded, Mapping) else {}
        loaded = json_read(Path(param_path))
        return dict(loaded) if isinstance(loaded, Mapping) else {}
    data = getattr(params_obj, "data", None)
    return dict(data) if isinstance(data, Mapping) else {}


def _populate_native_design_inputs(
    workspace: Workspace,
    step: EccStep,
    params: dict[str, Any],
) -> None:
    """Populate ``design_inputs`` required by native ``diff_sizing`` / ``diff_opt`` STA."""
    sizer_cfg = _read_json_optional(workspace.config.get("sizer"))
    existing = params.get("design_inputs")
    design_inputs: dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}

    tech_lef = getattr(workspace.pdk, "tech", None)
    lefs = list(getattr(workspace.pdk, "lefs", None) or [])
    libs = _collect_late_libs(workspace, sizer_cfg)
    sdc_path = step_tcl_path(workspace, step)
    sta_config = workspace.config.get(StepEnum.STA.value)

    if tech_lef:
        design_inputs.setdefault("tech_lef_path", str(tech_lef))
    if lefs:
        design_inputs.setdefault("lef_paths", [str(path) for path in lefs])
    if libs:
        design_inputs["lib_paths"] = [str(path) for path in libs]
    if sdc_path is not None:
        design_inputs["sdc_path"] = str(sdc_path)
    if sta_config:
        design_inputs.setdefault("sta_config", str(sta_config))
    design_inputs.setdefault("work_dir", str(_step_workdir(step) / "native_sta"))
    design_inputs.setdefault("timing_mode", "model_only")
    params["design_inputs"] = design_inputs


def prepare_native_dreamplace_config(
    workspace: Workspace,
    step: EccStep,
    spec: PlaceOptModeSpec,
) -> Path | None:
    """Write a native-compatible step DreamPlace JSON under ``<step>/script/``."""
    raw_path = workspace.config.get("dreamplace")
    if not raw_path:
        return None
    raw_data = json_read_strict(Path(raw_path))
    if not isinstance(raw_data, Mapping):
        raise ValueError(
            f"ecc-placeopt dreamplace config {raw_path} must be a JSON object, "
            f"got {type(raw_data).__name__}"
        )
    merged: dict[str, Any] = dict(raw_data)
    param_data = _workspace_parameter_data(workspace)
    if param_data:
        view = step_parameter_view(param_data, step.name)
        merged = apply_dreamplace_overrides(merged, view)
    normalized = _normalize_native_dreamplace_dict(merged, spec)
    if spec.mode in {"diff_sizing", "diff_opt"}:
        _populate_native_design_inputs(workspace, step, normalized)
    out_path = placeopt_dp_config_path(step)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not json_write(file_path=out_path, data=normalized):
        raise OSError(f"Failed to write native ecc-placeopt config: {out_path}")
    return out_path


def build_placeopt_argv(
    workspace: Workspace,
    step: EccStep,
    *,
    input_def: Path | None = None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    telemetry_json: Path | None = None,
    explicit_mode: str | None = None,
    mode_spec: PlaceOptModeSpec | None = None,
    dr_mode: str | None = None,
    sta_backend: str | None = None,
    sta_threads: int | None = None,
    rt_threads: int | None = None,
    checkpoint_dir: Path | None = None,
) -> list[str]:
    """Assemble the exact CLI argument list (excluding executable) for ``ecc-placeopt``."""
    sizer_path = workspace.config.get("sizer")
    sizer_cfg = _read_json_optional(sizer_path)
    placeopt_cfg = sizer_cfg.get("placeopt", {})
    if not isinstance(placeopt_cfg, Mapping):
        placeopt_cfg = {}

    spec = (
        mode_spec
        if mode_spec is not None
        else resolve_step_mode(workspace, step, explicit_mode=explicit_mode)
    )

    argv: list[str] = ["--mode", spec.mode]
    if spec.resume_from:
        argv.extend(["--resume-from", spec.resume_from])
    if spec.stop_after:
        argv.extend(["--stop-after", spec.stop_after])

    has_dp_config = False
    if spec.needs_dp_config and workspace.config.get("dreamplace"):
        native_dp_cfg = prepare_native_dreamplace_config(workspace, step, spec)
        if native_dp_cfg is not None:
            argv.extend(["--config", str(native_dp_cfg)])
            has_dp_config = True

    db_cfg = workspace.config.get("db")
    if db_cfg:
        argv.extend(["--db-config", str(db_cfg)])

    if spec.needs_sizer_config and sizer_path:
        argv.extend(["--sizer-config", str(sizer_path)])

    cts_cfg = workspace.config.get(StepEnum.CTS.value)
    if spec.needs_cts_config and cts_cfg:
        argv.extend(["--cts-config", str(cts_cfg)])

    rt_cfg = workspace.config.get(StepEnum.ROUTING.value)
    if spec.needs_rt_config and rt_cfg:
        argv.extend(["--rt-config", str(rt_cfg)])

    resolved_in_def = input_def or step.input.def_
    if resolved_in_def:
        argv.extend(["--def", str(resolved_in_def)])

    design_name = workspace.design.top_module or workspace.design.name
    argv.extend(["--design", str(design_name)])
    argv.extend(["--result-dir", str(_step_workdir(step))])

    if spec.needs_sta:
        backend = (sta_backend or str(placeopt_cfg.get("sta_backend", "opensta"))).strip().lower()
        if backend not in _VALID_STA_BACKENDS:
            raise ValueError(
                f"invalid ecc-placeopt sta_backend {backend!r}; expected one of "
                f"{sorted(_VALID_STA_BACKENDS)}"
            )
        argv.extend(["--sta-backend", backend])

        resolved_sta_threads = sta_threads or _positive_int(
            placeopt_cfg.get("sta_threads"), field_name="sta_threads"
        )
        if resolved_sta_threads is not None:
            argv.extend(["--sta-threads", str(resolved_sta_threads)])

        resolved_rt_threads = rt_threads or _positive_int(
            placeopt_cfg.get("rt_threads"), field_name="rt_threads"
        )
        if resolved_rt_threads is not None:
            argv.extend(["--rt-threads", str(resolved_rt_threads)])

        sdc_path = step_tcl_path(workspace, step)
        if sdc_path is not None:
            argv.extend(["--sdc", str(sdc_path)])

        for lib in _collect_late_libs(workspace, sizer_cfg):
            argv.extend(["--lib", str(lib)])
        for min_lib in _collect_early_libs(workspace, sizer_cfg):
            argv.extend(["--min-lib", str(min_lib)])

        late_captbl, early_res_captbl, early_captbl, late_temp, early_temp = _extract_captbl_fields(
            workspace, sizer_cfg
        )
        if late_captbl is not None:
            argv.extend(["--captbl", str(late_captbl)])
        if early_res_captbl is not None:
            argv.extend(["--early-res-captbl", str(early_res_captbl)])
        if early_captbl is not None:
            argv.extend(["--early-captbl", str(early_captbl)])
        if late_temp is not None:
            argv.extend(["--late-temp-c", f"{late_temp:g}"])
        if early_temp is not None:
            argv.extend(["--early-temp-c", f"{early_temp:g}"])

        min_layer, max_layer = _extract_route_layers(workspace, sizer_cfg)
        if min_layer:
            argv.extend(["--min-route-layer", min_layer])
        if max_layer:
            argv.extend(["--max-route-layer", max_layer])

        hold_stage = sizer_cfg.get("hold_stage")
        hold_stage_margin = (
            hold_stage.get("hold_margin") if isinstance(hold_stage, Mapping) else None
        )
        raw_hold_margin = (
            hold_stage_margin
            if hold_stage_margin is not None
            else sizer_cfg.get("hold_margin", placeopt_cfg.get("hold_margin"))
        )
        hold_margin = _finite_float(raw_hold_margin, field_name="hold_margin")
        if hold_margin is not None:
            argv.extend(["--hold-margin", f"{hold_margin:g}"])

        max_fanout = _positive_int(sizer_cfg.get("max_fanout"), field_name="max_fanout")
        if max_fanout is not None:
            argv.extend(["--max-fanout", str(max_fanout)])

        max_util = _finite_float(sizer_cfg.get("max_utilization"), field_name="max_utilization")
        if max_util is not None:
            if not (0.0 < max_util <= 1.0):
                raise ValueError(f"ecc-placeopt max_utilization must be in (0, 1], got {max_util}")
            argv.extend(["--max-utilization", f"{max_util:g}"])

        for pattern in _extract_dont_use(sizer_cfg):
            argv.extend(["--dont-use", pattern])

    if (
        spec.mode in {"unified_flow", "place_opt_unified"}
        and has_dp_config
        and spec.resume_from is None
        and spec.stop_after != "preplace"
    ):
        resolved_backend = (
            (sta_backend or str(placeopt_cfg.get("sta_backend", "opensta"))).strip().lower()
        )
        if resolved_backend == "opensta":
            phase2_engine = str(placeopt_cfg.get("phase2_engine", "physyn")).strip().lower()
            if phase2_engine and phase2_engine != "legacy":
                argv.extend(["--phase2-engine", phase2_engine])
                phase2_max_cones = _positive_int(
                    placeopt_cfg.get("phase2_max_cones", 10),
                    field_name="phase2_max_cones",
                )
                if phase2_max_cones is not None:
                    argv.extend(["--phase2-max-cones", str(phase2_max_cones)])
        two_tier_hfn = placeopt_cfg.get("enable_two_tier_hfn", True)
        argv.extend(["--enable-two-tier-hfn", "1" if two_tier_hfn else "0"])
        cone_opt_windows = _positive_int(
            placeopt_cfg.get("cone_opt_windows", 2),
            field_name="cone_opt_windows",
        )
        if cone_opt_windows is not None:
            argv.extend(["--cone-opt-windows", str(cone_opt_windows)])
        cone_opt_budget = _finite_float(
            placeopt_cfg.get("cone_opt_area_budget", 0.03),
            field_name="cone_opt_area_budget",
        )
        if cone_opt_budget is not None:
            argv.extend(["--cone-opt-area-budget", f"{cone_opt_budget:g}"])

    if spec.mode == "ccopt_unified":
        post_cts_opt = placeopt_cfg.get("enable_post_cts_opt", True)
        argv.extend(["--enable-post-cts-opt", "1" if post_cts_opt else "0"])

    if spec.needs_rt_config and spec.mode in {"unified_flow", "route_opt_unified"}:
        if "enable_detailed_route" in placeopt_cfg:
            enable_dr = placeopt_cfg["enable_detailed_route"]
            if isinstance(enable_dr, bool):
                argv.extend(["--enable-detailed-route", "1" if enable_dr else "0"])
            elif isinstance(enable_dr, int) and enable_dr in (0, 1):
                argv.extend(["--enable-detailed-route", str(enable_dr)])
            else:
                raise ValueError(
                    f"invalid ecc-placeopt enable_detailed_route {enable_dr!r}; "
                    "expected bool or 0/1"
                )
        elif spec.mode == "route_opt_unified" and spec.stop_after != "post_gr":
            argv.extend(["--enable-detailed-route", "1"])

        default_dr_mode = (
            "resident"
            if spec.mode == "route_opt_unified" and spec.stop_after != "post_gr"
            else None
        )
        resolved_dr_mode = dr_mode or (
            str(placeopt_cfg["dr_mode"]).strip().lower()
            if placeopt_cfg.get("dr_mode")
            else default_dr_mode
        )
        if resolved_dr_mode is not None:
            resolved_dr_mode = _DR_MODE_ALIASES.get(resolved_dr_mode, resolved_dr_mode)
            if resolved_dr_mode not in _VALID_DR_MODES:
                raise ValueError(
                    f"invalid ecc-placeopt dr_mode {resolved_dr_mode!r}; expected one of "
                    f"{sorted(_VALID_DR_MODES)}"
                )
            argv.extend(["--dr-mode", resolved_dr_mode])

    if checkpoint_dir is not None:
        argv.extend(["--checkpoint-dir", str(checkpoint_dir)])

    resolved_out_def = output_def or placeopt_staging_def(step)
    argv.extend(["--output-def", str(resolved_out_def)])

    if spec.writes_verilog:
        resolved_out_v = output_verilog or placeopt_staging_verilog(step)
        argv.extend(["--output-verilog", str(resolved_out_v)])

    if spec.mode == "macro_placement":
        argv.extend(["--macro-tcl", str(placeopt_macro_tcl_path(step))])
        argv.extend(["--ppa", str(placeopt_macro_ppa_path(step))])

    resolved_tel = telemetry_json or placeopt_telemetry_path(step)
    argv.extend(["--telemetry-json", str(resolved_tel)])
    return argv


def build_step_config(workspace: Workspace, step: EccStep) -> None:
    """Persist the deterministic ``ecc-placeopt`` invocation manifest and subflow."""
    manifest_path = placeopt_cmd_manifest_path(step)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    spec = resolve_step_mode(workspace, step)
    argv = build_placeopt_argv(workspace, step, mode_spec=spec)
    payload = {
        "schema_version": 1,
        "step_name": step.name,
        "tool": ToolName.PLACEOPT.value,
        "mode": spec.mode,
        "resume_from": spec.resume_from,
        "stop_after": spec.stop_after,
        "writes_verilog": spec.writes_verilog,
        "argv": argv,
        "staging_def": str(placeopt_staging_def(step)),
        "staging_verilog": str(placeopt_staging_verilog(step)) if spec.writes_verilog else None,
        "telemetry_json": str(placeopt_telemetry_path(step)),
    }
    json_write(file_path=manifest_path, data=payload)

    subflow = PlaceOptSubFlow(workspace=workspace, workspace_step=step)
    subflow.build_sub_flow()

    from .checklist import PlaceOptChecklist

    PlaceOptChecklist(workspace=workspace, workspace_step=step)
