#!/usr/bin/env python
import stat
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from chipcompiler.data.flow.controls import skip_display_plots_requested
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.design_input import existing_input_path
from chipcompiler.tools.ecc.geometry_reuse import (
    publish_reused_design_files,
    publish_reused_geometry,
)
from chipcompiler.tools.ecc.headless import headless_requested, save_headless
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.geometry import SNAPSHOT_STEPS, attach_clock_tree, validate_manifest
from chipcompiler.utility.file import write_text_atomic

_existing_input_path = existing_input_path


def _save_geometry_snapshot(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    *,
    clock_tree_graph: dict | None = None,
    native_tree: dict[str, Path] | None = None,
    clock_tree_stage_for_step,
    deduplicate_step_geometry,
) -> bool:
    geometry_dir = step.output.geometry
    if step.name not in SNAPSHOT_STEPS or geometry_dir is None:
        return True

    if native_tree and clock_tree_graph is not None:
        raise ValueError("Cannot combine native clock tree and graph request")
    stage = None if native_tree else clock_tree_stage_for_step(workspace, step.name)
    skip_thumbnail = skip_display_plots_requested(workspace)
    if headless_requested(workspace):
        return save_headless(
            step,
            ecc_module,
            stage,
            clock_tree_graph,
            skip_thumbnail=skip_thumbnail,
            native_tree=native_tree,
        )
    (geometry_dir / "headless.json").unlink(missing_ok=True)
    exporter = getattr(getattr(ecc_module, "ecc", None), "export_geometry_drc_display", None)
    if publish_reused_geometry(workspace, step, drc_display_exporter=exporter):
        return True
    if not ecc_module.geometry_snapshot_save(
        output_dir=geometry_dir,
        thumbnail_path=None if skip_thumbnail else step.output.image,
        include_drc=step.name == StepEnum.DRC.value,
        clock_tree_stage=stage,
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
    if native_tree:
        fields = validate_manifest(geometry_manifest)
        attach_clock_tree(geometry_dir, fields, native_tree)
        write_text_atomic(geometry_manifest, "".join(f"{k}={v}\n" for k, v in fields.items()))
    deduplicate_step_geometry(geometry_dir, workspace.directory)
    return True


def _snapshot_revision(manifest: Path | None) -> tuple[int, int, int] | None:
    """A successful no-op must not bind Replay to a previous attempt's manifest."""
    if manifest is None:
        return None
    try:
        info = manifest.stat(follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def save_data(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    *,
    _save_geometry_snapshot,
    json_read,
    feature_step: bool = True,
    native_tree: dict[str, Path] | None = None,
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

    manifest = step.output.geometry_manifest
    before = _snapshot_revision(manifest)
    saved = _save_geometry_snapshot(
        workspace, step, ecc_module, clock_tree_graph=clock_tree_graph, native_tree=native_tree
    )
    after = _snapshot_revision(manifest) if saved else None
    if after is not None and after != before:
        capture_native(ecc_module, final=True, final_geometry_manifest=manifest)
    else:
        capture_native(ecc_module, final=True)
    if not saved:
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
