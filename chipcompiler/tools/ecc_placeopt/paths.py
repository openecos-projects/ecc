"""Step construction, mode resolution, and workspace paths for ecc-placeopt."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chipcompiler.data.types import SkippableStepEnum, StepEnum, ToolName
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.subflow import SubFlow, stage_template
from chipcompiler.utility.path import require_path

from .corners import _read_json_optional

__all__ = [
    "PLACEOPT_CMD_MANIFEST_NAME",
    "PLACEOPT_TELEMETRY_NAME",
    "PlaceOptModeSpec",
    "PlaceOptSubFlow",
    "placeopt_cmd_manifest_path",
    "placeopt_dp_config_path",
    "placeopt_macro_ppa_path",
    "placeopt_macro_tcl_path",
    "placeopt_staging_def",
    "placeopt_staging_verilog",
    "placeopt_telemetry_path",
    "resolve_placeopt_mode",
    "resolve_step_mode",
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
