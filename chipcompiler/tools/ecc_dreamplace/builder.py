#!/usr/bin/env python

from pathlib import Path

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc import builder as ecc_builder
from chipcompiler.utility import json_write as json_write

from . import config
from .config import STEP_CONFIG_FILE as STEP_CONFIG_FILE
from .config import _apply_diff_sizing_defaults as _apply_diff_sizing_defaults
from .config import _apply_placement_buffering_profile as _apply_placement_buffering_profile
from .config import _apply_step_schema_defaults as _apply_step_schema_defaults
from .config import _apply_workspace_dreamplace_overrides as _apply_workspace_dreamplace_overrides
from .config import _candidate_drive_table_required as _candidate_drive_table_required
from .config import _current_parameter_data as _current_parameter_data
from .config import _dreamplace_overrides as _dreamplace_overrides
from .config import _resolve_diff_sizing_rc_mode as _resolve_diff_sizing_rc_mode
from .config import _resolve_profile as _resolve_profile
from .config import _set_step_fields as _set_step_fields
from .config import apply_parameter_overrides as apply_parameter_overrides
from .config import diff_sizing_rc_mode as diff_sizing_rc_mode
from .config import effective_config_path as effective_config_path
from .config import resolve_placement_parameters as resolve_placement_parameters
from .config import step_config_path as step_config_path
from .config import (
    validate_workspace_placement_parameters as validate_workspace_placement_parameters,
)
from .diff_opt import prepare_drive_table as prepare_diff_opt_drive_table


def write_step_config(workspace: Workspace, step: EccStep) -> Path:
    return config.write_step_config(
        workspace, step, prepare_drive_table=prepare_diff_opt_drive_table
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
    step = ecc_builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=input_def,
        input_verilog=input_verilog,
        input_db=input_db,
        output_def=output_def,
        output_verilog=output_verilog,
        output_gds=output_gds,
        step_directory=step_directory,
        tool="dreamplace",
        input_gds=input_gds,
    )

    return step


def build_step_space(step: WorkspaceStep) -> None:
    ecc_builder.build_step_space(step)


def build_step_config(workspace: Workspace, step: EccStep) -> None:
    # build ecc config
    ecc_builder.build_step_config(workspace, step)

    from .checklist import DreamplaceChecklist

    DreamplaceChecklist(workspace=workspace, workspace_step=step)
    write_step_config(workspace, step)
