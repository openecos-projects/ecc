"""Prepare one validated STA plan for serial or isolated execution."""

import os
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.data.types import StepEnum, is_sta_step
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc import corner_runner
from chipcompiler.tools.ecc.corner_runner import check_cancelled, corner_workers, run_corner_pool
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.design_input import require_design_input
from chipcompiler.tools.ecc.execution.constraints import step_tcl_path
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.sta_artifacts import (
    copy_sta_artifact,
    record_sta_published_corners,
    run_sta_attempt,
    sta_signoff_item_corners,
)
from chipcompiler.utility import json_read
from chipcompiler.utility.path import MissingPathError, require_path


def sta_workers(workspace, step) -> int:
    if not is_sta_step(step):
        return 1
    return corner_workers(workspace)


def get_sta_process_rss_mb(pid: int) -> float:
    return corner_runner.get_process_tree_rss_mb(pid)


def track_sta_process_memory(pid, stop_event, peak_memory):
    while True:
        peak_memory[0] = max(peak_memory[0], get_sta_process_rss_mb(pid))
        if stop_event.wait(0.1):
            return


@dataclass(frozen=True)
class StaCornerJob:
    work_dir: Path
    report_dir: Path
    feature_dir: Path
    log_path: Path
    config: str
    lib_paths: tuple[str, ...]
    min_lib_paths: tuple[str, ...]
    sdc_path: Path
    spef_path: str
    max_paths: int
    corner: str
    corner_name: str
    has_io_cells: bool
    rc: str
    temperature: int | float | str
    output_sdf: bool

    @property
    def supervision(self) -> Corner:
        return Corner("sta", self.corner, self.rc, str(self.temperature))

    @property
    def liberty_key(self) -> tuple[str, ...]:
        return self.lib_paths + self.min_lib_paths

    @property
    def label(self) -> str:
        return self.corner


def prepare_sta_jobs(
    workspace: Workspace,
    step: EccStep,
    module: ECCToolsModule,
    items: list[dict],
    sta_config: str | None,
) -> list[StaCornerJob]:
    if not items:
        workspace.logger.error("No signoff STA items found")
        return []
    if sta_config is None:
        workspace.logger.error("workspace STA config path is not configured")
        return []
    if not workspace.pdk.sdc or not os.path.isfile(workspace.pdk.sdc):
        workspace.logger.error("STA SDC does not exist: %s", workspace.pdk.sdc)
        return []

    output_sdf = corner_runner.sta_output_sdf(workspace)
    # Use the current iDB's instantiated PAD cells, not loaded IO libraries or stale features.
    if not module.feature_sammry(json_path=step.feature.db or ""):
        raise RuntimeError("Cannot export current iDB IO-cell count for signoff SDC")
    has_io_cells = json_read(step.feature.db or "")["Instances"]["iopads"]["num"] > 0
    generate_timing_scripts(workspace, has_io_cells=has_io_cells)

    work_dir = require_path((step.data.steps or {}).get(StepEnum.STA.value), "STA work directory")
    jobs = []
    destinations = set()
    scenarios = set()
    for index, item in enumerate(items):
        corner, temp, rc = item["corner"], item["temperature"], item["rcx_corner"]
        spef = item["spef_file"]
        libs = item["liberty_files"]
        min_libs = item.get("min_liberty_files", [])
        if not os.path.isfile(spef):
            workspace.logger.error(
                "STA SPEF does not exist for %s/%s at %sC: %s", corner, rc, temp, spef
            )
            return []
        missing = [path for path in [*libs, *min_libs] if not os.path.isfile(path)]
        if not libs or missing:
            workspace.logger.error(
                "STA liberty does not exist for %s: %s; missing: %s", corner, libs, missing
            )
            return []
        report = sta_artifact_directory(step.report.dir, corner, temp, rc)
        feature = sta_artifact_directory(step.feature.dir, corner, temp, rc)
        if report is None or feature is None:
            workspace.logger.error(
                "STA report or feature directory is not configured for %s/%s", corner, rc
            )
            return []
        if report in destinations or (corner, rc) in scenarios:
            workspace.logger.error("Duplicate STA corner: %s/%s", corner, rc)
            return []
        destinations.add(report)
        scenarios.add((corner, rc))
        sdc = step_tcl_path(workspace, step, corner=corner, rc=rc)
        if sdc is None or not sdc.is_file():
            workspace.logger.error("STA SDC does not exist for %s/%s: %s", corner, rc, sdc)
            return []
        jobs.append(
            StaCornerJob(
                work_dir=work_dir,
                report_dir=report,
                feature_dir=feature,
                log_path=Path(step.log.dir or work_dir) / f"sta-corner-{index}.log",
                config=sta_config,
                lib_paths=tuple(libs),
                min_lib_paths=tuple(min_libs),
                sdc_path=sdc,
                spef_path=spef,
                max_paths=workspace.parameters.data.get("sta_max_paths", 1000),
                corner=f"{report.parent.name}/{report.name}",
                corner_name=corner,
                has_io_cells=has_io_cells,
                rc=rc,
                temperature=temp,
                output_sdf=output_sdf,
            )
        )
    return jobs


def run_timing_corner(module: ECCToolsModule, job: StaCornerJob) -> None:
    from chipcompiler.replay.capture import anchor_native_capture
    from chipcompiler.replay.events import analysis_event

    context = {"corner": job.corner, "rc_corner": job.rc, "temperature_c": job.temperature}
    analysis_event("corner_started", "run sta", context)
    anchor_native_capture()
    module.run_timing(
        config=job.config,
        work_dir=job.work_dir,
        report_dir=job.report_dir,
        feature_dir=job.feature_dir,
        lib_paths=list(job.lib_paths),
        min_lib_paths=list(job.min_lib_paths),
        sdc_path=job.sdc_path,
        spef_path=job.spef_path,
        output_modes=("report", "structured"),
        output_sdf=job.output_sdf,
        max_paths=job.max_paths,
        corner=job.corner,
    )
    analysis_event("corner_completed", "run sta", context)


def run_staged_sta(
    workspace: Workspace, step: EccStep, jobs: list[StaCornerJob], workers: int
) -> None:
    data_dir = require_path(step.data.dir, "STA data directory")
    data_dir.mkdir(parents=True, exist_ok=True)
    require_path(step.log.dir, "STA log directory").mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="ecc-sta-", dir=data_dir) as directory:
        staged = []
        for index, job in enumerate(jobs):
            root = Path(directory) / str(index)
            task = replace(
                job,
                work_dir=root / "work",
                report_dir=root / "report",
                feature_dir=root / "feature",
            )
            for path in (task.work_dir, task.report_dir, task.feature_dir):
                path.mkdir(parents=True)
            staged.append(task)
        run_corner_pool(
            require_design_input(workspace, step),
            run_timing_corner,
            staged,
            workers,
            lambda: check_cancelled(workspace),
        )
        for job, task in zip(jobs, staged, strict=True):
            for source, destination in (
                (task.report_dir, job.report_dir),
                (task.feature_dir, job.feature_dir),
            ):
                for artifact in source.iterdir():
                    if artifact.is_file():
                        copy_sta_artifact(artifact, destination)


def run_parallel_sta(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None,
    workers: int,
    *,
    collect_sta_signoff_items,
    get_eda_instance,
    run_prepared_sta,
) -> bool:
    def execute() -> bool:
        items = collect_sta_signoff_items(workspace, step)
        record_sta_published_corners(step, sta_signoff_item_corners(items))
        if not step.analysis.dir:
            return False
        module = get_eda_instance(workspace, step, ecc_module)
        if module is None:
            return False
        try:
            return run_prepared_sta(workspace, step, module, items, workers)
        except MissingPathError:
            return False

    return run_sta_attempt(step, execute, workspace=workspace)
