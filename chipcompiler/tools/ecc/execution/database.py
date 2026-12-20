#!/usr/bin/env python
import os
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from chipcompiler.data.flow.controls import skip_display_plots_requested
from chipcompiler.data.types import SkippableStepEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.geometry_reuse import (
    publish_reused_design_files,
    publish_reused_geometry,
)
from chipcompiler.tools.ecc.module import ECCToolsModule


def _existing_input_path(path: Path | None) -> str | None:
    if not path:
        return None

    path_text = os.fspath(path)
    gzip_path = path_text if path_text.endswith(".gz") else f"{path_text}.gz"
    plain_path = path_text[:-3] if path_text.endswith(".gz") else path_text

    if os.path.exists(gzip_path):
        return gzip_path
    if os.path.exists(plain_path):
        return plain_path

    return None


_GEOMETRY_SNAPSHOT_STEPS = frozenset(
    {
        StepEnum.PRE_FLOORPLAN.value,
        StepEnum.MACRO_PLACEMENT.value,
        StepEnum.POST_FLOORPLAN.value,
        StepEnum.PLACEMENT.value,
        SkippableStepEnum.DIFF_OPT.value,
        StepEnum.DIFF_SIZING.value,
        StepEnum.CTS.value,
        SkippableStepEnum.TIMING_OPT.value,
        StepEnum.LEGALIZATION.value,
        StepEnum.ROUTING.value,
        StepEnum.DRC.value,
        StepEnum.LVS.value,
        StepEnum.FILLER.value,
        StepEnum.RCX.value,
        StepEnum.STA.value,
        StepEnum.ANTENNA_CHECK.value,
        StepEnum.POWER_ANALYSIS.value,
        StepEnum.EMIR.value,
    }
)


def _save_geometry_snapshot(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    *,
    clock_tree_graph: dict | None = None,
    clock_tree_stage_for_step,
    deduplicate_step_geometry,
) -> bool:
    geometry_dir = step.output.geometry
    if step.name not in _GEOMETRY_SNAPSHOT_STEPS or geometry_dir is None:
        return True

    exporter = getattr(getattr(ecc_module, "ecc", None), "export_geometry_drc_display", None)
    if publish_reused_geometry(workspace, step, drc_display_exporter=exporter):
        return True
    if not ecc_module.geometry_snapshot_save(
        output_dir=geometry_dir,
        thumbnail_path=None if skip_display_plots_requested(workspace) else step.output.image,
        include_drc=step.name == StepEnum.DRC.value,
        clock_tree_stage=clock_tree_stage_for_step(workspace, step.name),
        clock_tree_graph=clock_tree_graph,
    ):
        workspace.logger.error("Failed to write geometry snapshot for %s", step.name)
        return False
    geometry_manifest = step.output.geometry_manifest
    if geometry_manifest is None or not geometry_manifest.is_file():
        workspace.logger.error(
            "Geometry snapshot manifest is missing for %s: %s",
            step.name,
            geometry_manifest,
        )
        return False
    deduplicate_step_geometry(geometry_dir, workspace.directory)
    return True


def save_data(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    *,
    _save_geometry_snapshot,
    json_read,
    feature_step: bool = True,
    clock_tree_graph: dict | None = None,
) -> bool:
    """
    module is ecc module from db engine,
    eda instacnce may initialize data from this module if module has been set
    """
    if ecc_module is None:
        return False
    if not publish_reused_design_files(workspace, step):
        if ecc_module.def_save(def_path=step.output.def_ or "") is False:
            workspace.logger.error("Failed to write DEF for %s", step.name)
            return False
        if ecc_module.verilog_save(output_verilog=step.output.verilog or "") is False:
            workspace.logger.error("Failed to write Verilog for %s", step.name)
            return False
    from chipcompiler.replay.capture import capture_native

    capture_native(ecc_module, final=True)
    if not _save_geometry_snapshot(workspace, step, ecc_module, clock_tree_graph=clock_tree_graph):
        return False
    # View JSON serialization is intentionally skipped. The GUI reads the
    # geometry snapshot generated above instead.
    if ecc_module.feature_sammry(json_path=step.feature.db or "") is False:
        workspace.logger.error("Failed to write database feature summary for %s", step.name)
        return False
    if (
        feature_step
        and ecc_module.feature_step(step=step.name, json_path=step.feature.step or "") is False
    ):
        workspace.logger.error("Failed to write step feature for %s", step.name)
        return False

    if ecc_module.report_summary(path=step.report.db or "") is False:
        workspace.logger.error("Failed to write database report for %s", step.name)
        return False

    # update parameters
    db_json = json_read(step.feature.db or "")
    if len(db_json) > 0:
        from chipcompiler.data.parameter import save_parameter, update_parameters

        die_bounding_width = db_json.get("Design Layout", {}).get("die_bounding_width", 0)
        die_bounding_height = db_json.get("Design Layout", {}).get("die_bounding_height", 0)
        die_area = db_json.get("Design Layout", {}).get("die_area", 0)

        core_bounding_width = db_json.get("Design Layout", {}).get("core_bounding_width", 0)
        core_bounding_height = db_json.get("Design Layout", {}).get("core_bounding_height", 0)
        core_area = db_json.get("Design Layout", {}).get("core_area", 0)

        margin = workspace.parameters.data.get("core", {}).get("margin", [0, 0])

        # Preserve the requested aspect ratio: site-aligned geometry is an
        # output, not a new input for the next floorplan stage.
        update_param = {
            "core": {
                "size": [core_bounding_width, core_bounding_height],
                "area": core_area,
                "bounding_box": (
                    f"({margin[0]} , {margin[1]}) "
                    f"({core_bounding_width + margin[0]} , {core_bounding_height + margin[1]})"
                ),
            },
        }
        # In die_util mode the realized die dimensions are outputs of the
        # geometry solver, not inputs: re-pinning "[params.die] size" would
        # make every later config refresh force die_size and invalidate the
        # utilization the floorplan just consumed. Only die_size workspaces
        # keep the explicit-size pin.
        floorplan_mode = None
        try:
            floorplan_config = json_read(workspace.config[StepEnum.FLOORPLAN.value])
            floorplan_mode = (floorplan_config.get("die_builder") or {}).get("mode")
        except (OSError, ValueError, KeyError):
            floorplan_mode = None
        if floorplan_mode != "die_util":
            update_param = {
                "die": {"size": [die_bounding_width, die_bounding_height], "area": die_area},
                **update_param,
            }

        parameters = replace(workspace.parameters, data=deepcopy(workspace.parameters.data))
        update_parameters(parameters_src=update_param, parameters_target=parameters.data)
        if not save_parameter(parameters):
            workspace.logger.error("Failed to persist updated parameters after %s", step.name)
            return False
        workspace.parameters.data = parameters.data

    return True
