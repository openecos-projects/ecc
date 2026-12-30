"""Assemble PlaceOpt Liberty, SDC, CapTable, temperature, and hold-margin scenarios."""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.data.pdk.profiles import require_installed_liberty
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.sdc import is_generated_sdc
from chipcompiler.data.workspace.timing_constraints import scenario_tcl_path, timing_scenarios
from chipcompiler.utility.json import json_read_strict

from .liberty import (
    hold_libraries as hold_libraries,
)
from .liberty import (
    liberty_groups,
    select_min_libs,
    select_secondary_setup_libs,
    select_setup_libs,
    setup_corner_preferences,
)
from .rc_tables import resolve_rc_tables
from .utility import PlaceOptCapabilities, resolve_sta_backend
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
    secondary_setup_sdc_path: Path | None = None


def placeopt_section(config: Mapping[str, Any]) -> Mapping[str, Any]:
    native = config.get("placeopt")
    if native is not None and not isinstance(native, Mapping):
        raise ValueError("optimization placeopt section must be an object")
    return native or {}


def _wcl_sdc(
    workspace: Workspace, step: EccStep, config: Mapping[str, Any], primary: Path, group_rc: str
) -> Path | None:
    from chipcompiler.tools.ecc.execution.constraints import reads_clock_tree, step_tcl_path

    if not is_generated_sdc(workspace.pdk.sdc):
        return primary
    if group_rc:
        # RC-specific Liberty must use its own generated derates.
        return step_tcl_path(workspace, step, corner="WCL", rc=group_rc)
    scenarios = {item.rc: item for item in timing_scenarios(workspace) if item.corner == "WCL"}
    if not scenarios:
        return primary
    _, rc = setup_corner_preferences(config)
    scenario = next(
        (scenarios[key] for key in (rc, "Cworst", "RCworst") if key in scenarios),
        next(iter(scenarios.values())),
    )
    return scenario_tcl_path(workspace.directory, scenario, post_cts=reads_clock_tree(step))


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
    workspace: Workspace,
    step: EccStep,
    optimization: dict[str, Any] | None = None,
    *,
    capabilities: PlaceOptCapabilities | None = None,
) -> ScenarioInputs:
    config = optimization if optimization is not None else optimization_baseline(workspace)
    native = placeopt_section(config)
    settings = {**config, **native}

    groups = liberty_groups(workspace)
    setup_libs, selected_setup_corner = select_setup_libs(workspace, groups, config)
    libs = tuple(setup_libs)
    require_installed_liberty(libs)

    sdc = workspace.pdk.sdc
    if sdc:
        from chipcompiler.tools.ecc.execution.constraints import step_tcl_path

        sdc = step_tcl_path(workspace, step)

    sec_libs: list[Path] = []
    sec_sdc = None
    sec_temp = None
    if (
        step.name == StepEnum.ROUTING
        and wcl_setup_guard_enabled(native)
        and sdc is not None
        and selected_setup_corner == "MAX"
        and resolve_sta_backend(native, capabilities) == "opensta"
    ):
        sec_libs, sec_temp, group_rc = select_secondary_setup_libs(
            workspace, groups, selected_setup_corner, config
        )
        if sec_libs:
            require_installed_liberty(sec_libs)
            sec_sdc = _wcl_sdc(workspace, step, config, sdc, group_rc)

    rc = resolve_rc_tables(workspace, groups, selected_setup_corner, settings)

    hold_stage = config.get("hold_stage")
    default_margin = hold_stage.get("hold_margin", 0.1) if isinstance(hold_stage, Mapping) else 0.1
    raw_margin = settings.get("hold_margin_ns", default_margin)
    if isinstance(raw_margin, bool):
        raise ValueError("PlaceOpt hold margin must be finite and nonnegative")
    margin = float(raw_margin)
    if not math.isfinite(margin) or margin < 0:
        raise ValueError("PlaceOpt hold margin must be finite and nonnegative")

    return ScenarioInputs(
        setup_libs=libs,
        secondary_setup_libs=tuple(sec_libs),
        secondary_setup_temp_c=sec_temp,
        secondary_setup_sdc_path=sec_sdc,
        min_libs=tuple(select_min_libs(workspace, groups, config)),
        sdc_path=sdc,
        late_captbl=rc.late_captbl,
        early_captbl=rc.early_captbl,
        early_res_captbl=rc.early_res_captbl,
        late_temp_c=rc.late_temp_c,
        early_temp_c=rc.early_temp_c,
        dont_use=tuple(dict.fromkeys([*workspace.pdk.dont_use, *settings.get("dont_use", [])])),
        vt_suffixes=tuple(config.get("vt_suffixes", [])),
        hold_margin_ns=margin,
        rc_provenance=rc.rc_provenance,
    )
