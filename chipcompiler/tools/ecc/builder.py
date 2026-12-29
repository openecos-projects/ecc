#!/usr/bin/env python
from pathlib import Path

from chipcompiler.data.artifacts.names import (
    GEOMETRY_MANIFEST_FILENAME,
    QOR_SUMMARY_FILENAME,
    output_verilog_path,
)
from chipcompiler.data.flow.controls import geometry_snapshot_requested
from chipcompiler.data.step import new_step_directory
from chipcompiler.data.types import SkippableStepEnum, StepEnum
from chipcompiler.data.workspace.layout import (
    ChecklistState,
    EccAnalysis,
    EccData,
    EccFeature,
    EccOutput,
    EccReport,
    EccScript,
    EccStep,
    LogPaths,
    StepInput,
    SubflowState,
)
from chipcompiler.data.workspace.macro_location import (
    macro_engine,
    macro_placements,
    manual_placement_required,
)
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.data.workspace.paths import build_workspace_config_paths
from chipcompiler.data.workspace.refresh import update_step_config
from chipcompiler.tools.ecc.sta_artifacts import preserve_sta_published_corners

QOR_METRICS_FILENAME = "qor_metrics.json"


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
    tool: str = "ecc",
) -> EccStep:
    """
    Build the given step in the specified workspace.
    """

    directory = (
        Path(step_directory)
        if step_directory
        else Path(workspace.directory) / new_step_directory(step_name, tool)
    )
    design = workspace.design.name
    output_dir = directory / "output"
    data_dir = directory / "data"
    sta_dir = data_dir / "sta"
    feature_dir = directory / "feature"
    report_dir = directory / "report"
    analysis_dir = directory / "analysis"
    qor_metrics_path = analysis_dir / QOR_METRICS_FILENAME
    capture_geometry = step_name == StepEnum.DEFVIEW.value or geometry_snapshot_requested(workspace)
    output_geometry = output_dir / "geometry" if capture_geometry else None

    return EccStep(
        name=step_name,
        tool=tool,
        version="0.1",
        directory=directory,
        input=StepInput(
            def_=Path(input_def) if input_def else None,
            verilog=Path(input_verilog) if input_verilog else None,
            db=Path(input_db) if input_db else None,
            gds=Path(input_gds) if input_gds else None,
        ),
        output=EccOutput(
            dir=output_dir,
            def_=Path(output_def) if output_def else output_dir / f"{design}_{step_name}.def.gz",
            verilog=(
                Path(output_verilog)
                if output_verilog
                else output_verilog_path(directory, design, step_name)
            ),
            gds=Path(output_gds) if output_gds else output_dir / f"{design}_{step_name}.gds",
            db=output_dir / f"{design}_{step_name}_db",
            image=output_dir / f"{design}_{step_name}.png" if capture_geometry else None,
            json=output_dir / f"{design}_{step_name}.json",
            geometry=output_geometry,
            geometry_manifest=output_geometry / GEOMETRY_MANIFEST_FILENAME
            if output_geometry
            else None,
            lef=output_dir / f"{design}_{step_name}.lef",
            lib=output_dir / f"{design}_{step_name}.lib",
            spef=[],
        ),
        data=EccData(
            dir=data_dir,
            steps={
                StepEnum.PRE_FLOORPLAN.value: data_dir / "fp",
                StepEnum.MACRO_PLACEMENT.value: data_dir / "macro",
                StepEnum.POST_FLOORPLAN.value: data_dir / "fp",
                StepEnum.PREPLACE.value: data_dir / "preplace",
                StepEnum.PLACEMENT.value: data_dir / "pl",
                SkippableStepEnum.DIFF_OPT.value: data_dir / "diff_opt",
                StepEnum.DIFF_SIZING.value: data_dir / "diff_sizing",
                StepEnum.LEGALIZATION.value: data_dir / "pl",
                StepEnum.FILLER.value: data_dir / "mj",
                StepEnum.CTS.value: data_dir / "cts",
                SkippableStepEnum.TIMING_OPT.value: data_dir / "to",
                StepEnum.ROUTING.value: data_dir / "rt",
                StepEnum.STA.value: sta_dir,
                StepEnum.POWER_ANALYSIS.value: data_dir / "pw",
                StepEnum.EMIR.value: data_dir / "emir",
                StepEnum.DRC.value: data_dir / "drc",
                StepEnum.ANTENNA_CHECK.value: data_dir / "mj",
                StepEnum.LVS.value: data_dir / "lvs",
                StepEnum.RCX.value: data_dir / "rcx",
            },
        ),
        feature=EccFeature(
            dir=feature_dir,
            db=feature_dir / f"{step_name}.db.json",
            step=feature_dir / f"{step_name}.step.json",
            map=feature_dir / f"{step_name}.map.json",
            sta={
                "dir": feature_dir,
                "qor_summary_root": feature_dir,
                "timing_paths_root": feature_dir,
            },
        ),
        report=EccReport(
            dir=report_dir,
            db=report_dir / f"{step_name}.db.rpt",
            step=report_dir / f"{step_name}.rpt",
            sta={"dir": report_dir},
        ),
        log=LogPaths(
            dir=directory / "log",
            file=directory / "log" / f"{step_name}.log",
        ),
        script=EccScript(
            dir=directory / "script",
            main=directory / "script" / f"{step_name}_main.tcl",
        ),
        analysis=EccAnalysis(
            dir=analysis_dir,
            metrics=qor_metrics_path,
            qor_metrics=qor_metrics_path,
            qor_summary=analysis_dir / QOR_SUMMARY_FILENAME,
            qor_hotspots=analysis_dir / "qor_hotspots.json",
            sta_timing_issues=analysis_dir / "sta_timing_issues.json",
            statis_csv=analysis_dir / f"{step_name}_statis.csv",
        ),
        subflow=SubflowState(path=directory / "subflow.json", steps=[]),
        checklist=ChecklistState(path=directory / "checklist.json", checklist=[]),
    )


def build_sub_flow(workspace: Workspace, workspace_step: WorkspaceStep):
    from .subflow import EccSubFlow

    subflow = EccSubFlow(workspace=workspace, workspace_step=workspace_step)

    subflow.build_sub_flow()


def build_checklist(workspace: Workspace, workspace_step: EccStep):
    from .checklist import EccChecklist

    checklist = EccChecklist(workspace=workspace, workspace_step=workspace_step)

    checklist.build_checklist()


def build_step_space(step: WorkspaceStep) -> None:
    """
    Create the workspace directories for the given step.
    """
    if step.directory is None:
        raise ValueError(f"{step.name} step directory is not configured")
    step_directory = Path(step.directory)

    step_directory.mkdir(parents=True, exist_ok=True)
    Path(step.output.dir or step_directory / "output").mkdir(parents=True, exist_ok=True)
    Path(step.data.dir or step_directory / "data").mkdir(parents=True, exist_ok=True)
    Path(step.feature.dir or step_directory / "feature").mkdir(parents=True, exist_ok=True)
    Path(step.report.dir or step_directory / "report").mkdir(parents=True, exist_ok=True)
    Path(step.log.dir or step_directory / "log").mkdir(parents=True, exist_ok=True)
    Path(step.script.dir or step_directory / "script").mkdir(parents=True, exist_ok=True)
    Path(step.analysis.dir or step_directory / "analysis").mkdir(parents=True, exist_ok=True)

    if isinstance(step.data, EccData):
        active = step.data.steps.get(step.name)
        if isinstance(active, Path):
            active.mkdir(parents=True, exist_ok=True)


def build_step_config(workspace: Workspace, step: EccStep):
    """
    Build the configuration files for the given step based on the parameters.
    """
    # build subflow json
    build_sub_flow(workspace=workspace, workspace_step=step)

    if step.name == StepEnum.STA.value:
        preserve_sta_published_corners(step)
    build_checklist(workspace=workspace, workspace_step=step)

    if not workspace.config:
        workspace.config = build_workspace_config_paths(workspace)

    # reload parameters
    from chipcompiler.data.parameter import reload_parameter

    if workspace.parameters.path is not None:
        workspace.parameters = reload_parameter(workspace.parameters.path, workspace.parameters)

    update_step_config(workspace=workspace, step=step)

    if (
        step.name == StepEnum.MACRO_PLACEMENT.value
        and not manual_placement_required(workspace)
        and not macro_placements(workspace)
        and macro_engine(workspace) == "dreamplace"
    ):
        from chipcompiler.tools.ecc_dreamplace.utility import is_eda_exist

        if is_eda_exist():
            from chipcompiler.tools.ecc_dreamplace.config import write_step_config

            write_step_config(workspace, step)

    if step.name == StepEnum.RCX.value:
        from chipcompiler.utility import json_read

        from .spef_io import is_spef_path

        rcx_config = json_read(workspace.config[f"{StepEnum.RCX.value}"])
        step.output.spef = [
            Path(spef_path)
            for corner in rcx_config.get("corners", [])
            for spef_item in (
                corner.get("spef_file", [])
                if isinstance(corner.get("spef_file", []), list)
                else [corner.get("spef_file", "")]
            )
            for spef_path in (spef_item.values() if isinstance(spef_item, dict) else [spef_item])
            if spef_path and is_spef_path(spef_path)
        ]
