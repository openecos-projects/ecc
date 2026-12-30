"""Assemble PlaceOpt Liberty, SDC, CapTable, temperature, and hold-margin scenarios."""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.data.pdk.profiles import require_installed_liberty
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility.json import json_read_strict

from .liberty import (
    hold_libraries as hold_libraries,
)
from .liberty import (
    liberty_groups,
    select_min_libs,
    select_secondary_setup_libs,
    select_setup_libs,
)
from .rc_tables import resolve_rc_tables
from .values import bool_flag


@dataclass(frozen=True)
class ScenarioInputs:
    setup_libs: tuple[Path, ...] = ()
    min_libs: tuple[Path, ...] = ()
    sdc_path: Path | None = None
    late_captbl: Path | None = None
    early_captbl: Path | None = None
    early_res_captbl: Path | None = None
    late_temp_c: float | None = None
    early_temp_c: float | None = None
    dont_use: tuple[str, ...] = ()
    vt_suffixes: tuple[str, ...] = ()
    hold_margin_ns: float = 0.1
    rc_provenance: dict[str, Any] = field(default_factory=dict)
    secondary_setup_libs: tuple[Path, ...] = ()
    secondary_setup_temp_c: float | None = None


def wcl_setup_guard_enabled(native: Mapping[str, Any]) -> bool:
    return bool_flag(
        native.get("enable_wcl_setup_guard", True), field_name="enable_wcl_setup_guard"
    )


def optimization_baseline(workspace: Workspace) -> dict[str, Any]:
    path = workspace.config.get("optimization")
    if not path or not path.is_file():
        path = workspace.config.get("sizer")
    return json_read_strict(path) if path else {}


def min_corner_libs(workspace: Workspace) -> list[Path]:
    return select_min_libs(workspace, liberty_groups(workspace), optimization_baseline(workspace))


def build_scenario_inputs(
    workspace: Workspace, step: EccStep, optimization: dict[str, Any] | None = None
) -> ScenarioInputs:
    config = optimization if optimization is not None else optimization_baseline(workspace)
    placeopt_section = config.get("placeopt")
    if placeopt_section is not None and not isinstance(placeopt_section, Mapping):
        raise ValueError("optimization placeopt section must be an object")
    native: dict[str, Any] = {**config, **(placeopt_section or {})}

    groups = liberty_groups(workspace)
    setup_libs, selected_setup_corner = select_setup_libs(workspace, groups, config)
    libs = tuple(setup_libs)
    require_installed_liberty(libs)

    sec_libs: list[Path] = []
    sec_temp = None
    if wcl_setup_guard_enabled(native) and selected_setup_corner == "MAX":
        sec_libs, sec_temp = select_secondary_setup_libs(
            workspace, groups, selected_setup_corner, config
        )
        if sec_libs:
            require_installed_liberty(sec_libs)

    rc = resolve_rc_tables(workspace, groups, selected_setup_corner, native)

    hold_stage = config.get("hold_stage")
    default_margin = hold_stage.get("hold_margin", 0.1) if isinstance(hold_stage, Mapping) else 0.1
    raw_margin = native.get("hold_margin_ns", default_margin)
    if isinstance(raw_margin, bool):
        raise ValueError("PlaceOpt hold margin must be finite and nonnegative")
    margin = float(raw_margin)
    if not math.isfinite(margin) or margin < 0:
        raise ValueError("PlaceOpt hold margin must be finite and nonnegative")

    sdc = workspace.pdk.sdc
    if sdc:
        from chipcompiler.tools.ecc.execution.constraints import step_tcl_path

        sdc = step_tcl_path(workspace, step)

    return ScenarioInputs(
        setup_libs=libs,
        secondary_setup_libs=tuple(sec_libs),
        secondary_setup_temp_c=sec_temp if sec_libs else None,
        min_libs=tuple(select_min_libs(workspace, groups, config)),
        sdc_path=sdc,
        late_captbl=rc.late_captbl,
        early_captbl=rc.early_captbl,
        early_res_captbl=rc.early_res_captbl,
        late_temp_c=rc.late_temp_c,
        early_temp_c=rc.early_temp_c,
        dont_use=tuple(dict.fromkeys([*workspace.pdk.dont_use, *native.get("dont_use", [])])),
        vt_suffixes=tuple(config.get("vt_suffixes", [])),
        hold_margin_ns=margin,
        rc_provenance=rc.rc_provenance,
    )
