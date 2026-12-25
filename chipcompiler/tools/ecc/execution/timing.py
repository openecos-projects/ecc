#!/usr/bin/env python
import os
from pathlib import Path

from chipcompiler.tools.ecc.measurements.artifacts import save_step_feature_facts

from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.tools.ecc.sta_artifacts import (
    record_sta_published_corners,
    sta_signoff_item_corners,
)
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from chipcompiler.utility import json_read

from .operations import StepOperations


def run_prepared_sta(
    workspace,
    step,
    ecc_module,
    execute_corner,
    *,
    ops: StepOperations,
    collect_sta_signoff_items,
    _workspace_sta_config_path,
    generate_timing_scripts,
    step_tcl_path,
) -> bool:
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)
    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    signoff_items = collect_sta_signoff_items(workspace, step)
    if not signoff_items:
        workspace.logger.error("No signoff STA items found")
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
        return False
    record_sta_published_corners(step, sta_signoff_item_corners(signoff_items))
    sta_config = _workspace_sta_config_path(workspace)
    if sta_config is None:
        workspace.logger.error("workspace STA config path is not configured")
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
        return False

    if not workspace.pdk.sdc or not os.path.exists(workspace.pdk.sdc):
        workspace.logger.error("STA SDC does not exist: %s", workspace.pdk.sdc)
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
        return False

    # Use the current iDB's instantiated PAD cells, not loaded IO libraries or stale features.
    if not ecc_module.feature_sammry(json_path=step.feature.db or ""):
        raise RuntimeError("Cannot export current iDB IO-cell count for signoff SDC")
    has_io_cells = json_read(step.feature.db or "")["Instances"]["iopads"]["num"] > 0
    generate_timing_scripts(workspace, has_io_cells=has_io_cells)

    if execute_corner is None:
        from .parallel import serial_timing_runner

        execute_corner = serial_timing_runner(ecc_module, len(signoff_items))
    scenarios: dict[str, str] = {}
    for signoff_item in signoff_items:
        corner_name = signoff_item["corner"]
        temperature = signoff_item["temperature"]
        rcx_corner_name = signoff_item["rcx_corner"]
        liberty_files = signoff_item["liberty_files"]
        min_liberty_files = signoff_item.get("min_liberty_files", [])
        spef_file = signoff_item["spef_file"]

        if not os.path.exists(spef_file):
            workspace.logger.error(
                "STA SPEF does not exist for %s/%s at %sC: %s",
                corner_name,
                rcx_corner_name,
                temperature,
                spef_file,
            )
            sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
            return False

        missing_liberty_files = [
            lib_path
            for lib_path in [*liberty_files, *min_liberty_files]
            if not os.path.exists(lib_path)
        ]
        if len(liberty_files) <= 0 or missing_liberty_files:
            workspace.logger.error(
                "STA liberty does not exist for %s: %s; missing: %s",
                corner_name,
                liberty_files,
                missing_liberty_files,
            )
            sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
            return False

        report_dir = sta_artifact_directory(
            step.report.dir or "",
            corner_name,
            temperature,
            rcx_corner_name,
        )
        feature_dir = sta_artifact_directory(
            step.feature.dir or "",
            corner_name,
            temperature,
            rcx_corner_name,
        )
        if report_dir is None or feature_dir is None:
            workspace.logger.error(
                "STA report or feature directory is not configured for %s/%s",
                corner_name,
                rcx_corner_name,
            )
            sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
            return False

        corner = f"{report_dir.parent.name}/{report_dir.name}"
        sdc_path = step_tcl_path(
            workspace,
            step,
            corner=corner_name,
            rc=rcx_corner_name,
        )
        assert sdc_path is not None  # The source constraint was validated above.

        replay_context = {
            "corner": corner,
            "rc_corner": rcx_corner_name,
            "temperature_c": temperature,
        }
        execute_corner(
            replay_context,
            config=sta_config,
            work_dir=(step.data.steps or {}).get(StepEnum.STA.value, ""),
            report_dir=report_dir,
            feature_dir=feature_dir,
            lib_paths=liberty_files,
            min_lib_paths=min_liberty_files,
            sdc_path=sdc_path,
            spef_path=spef_file,
            output_modes=("report", "structured"),
            output_sdf=True,
            max_paths=workspace.parameters.data.get("sta_max_paths", 1000),
            corner=corner,
        )
        try:
            scenarios[corner] = Path(sdc_path).relative_to(workspace.directory).as_posix()
        except ValueError:
            scenarios[corner] = str(sdc_path)

        workspace.logger.info(
            "STA artifacts for %s/%s at %sC saved to report=%s feature=%s",
            corner_name,
            rcx_corner_name,
            temperature,
            report_dir,
            feature_dir,
        )

    sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Success)

    result = ops.save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
    )
    if result and getattr(step.feature, "step", None):
        result = save_step_feature_facts(step, "constraints", {"scenarios": scenarios})
    return finalize_save_stage(
        sub_flow,
        saved=result,
        on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
    )
