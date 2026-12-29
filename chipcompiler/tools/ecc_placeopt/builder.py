"""Step construction and public builder API for ecc-placeopt."""

from __future__ import annotations

from pathlib import Path

from chipcompiler.data.step import new_step_directory
from chipcompiler.data.types import ToolName
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc import builder as ecc_builder

from .argv import (
    build_placeopt_argv,
    build_step_config,
    prepare_native_dreamplace_config,
)
from .paths import (
    PLACEOPT_CMD_MANIFEST_NAME,
    PLACEOPT_DP_CONFIG_NAME,
    PLACEOPT_MACRO_PPA_NAME,
    PLACEOPT_MACRO_TCL_NAME,
    PLACEOPT_STAGING_DEF_NAME,
    PLACEOPT_STAGING_VERILOG_NAME,
    PLACEOPT_TELEMETRY_NAME,
    PlaceOptModeSpec,
    PlaceOptSubFlow,
    _step_workdir,
    placeopt_cmd_manifest_path,
    placeopt_dp_config_path,
    placeopt_macro_ppa_path,
    placeopt_macro_tcl_path,
    placeopt_staging_def,
    placeopt_staging_verilog,
    placeopt_telemetry_path,
    resolve_placeopt_mode,
    resolve_step_mode,
)

__all__ = [
    "PLACEOPT_CMD_MANIFEST_NAME",
    "PLACEOPT_DP_CONFIG_NAME",
    "PLACEOPT_MACRO_PPA_NAME",
    "PLACEOPT_MACRO_TCL_NAME",
    "PLACEOPT_STAGING_DEF_NAME",
    "PLACEOPT_STAGING_VERILOG_NAME",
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
