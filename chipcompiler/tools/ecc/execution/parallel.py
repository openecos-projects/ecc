"""Prepare one validated STA plan for serial or isolated execution."""

import os
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.data.types import StepEnum, is_sta_step
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc import corner_runner
from chipcompiler.tools.ecc.corner_runner import check_cancelled, corner_workers, run_corner_pool
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.design_input import (
    DesignInputSpec,
    corner_design_input,
    require_design_input,
)
from chipcompiler.tools.ecc.execution.constraints import prepare_loaded_context, step_tcl_path
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.sta_artifacts import (
    copy_sta_artifact,
    record_sta_published_corners,
    run_sta_attempt,
    sta_signoff_item_corners,
)
from chipcompiler.utility import json_read
from chipcompiler.utility.binary_v3_toc import BUNDLE_DOMAIN, BinaryV3Toc, inspect_binary_v3
from chipcompiler.utility.path import MissingPathError, require_path

from ..artifact_reuse import copy_design_file, existing_input_bundle, reusable_db_summary
from ..layout_parameters import persist_layout_parameters
from .database import write_data

# SymbolTable, LibMastersPod, DesignGlobalPod, DesignInstancesPod,
# DesignNetlistCsrPod, DesignGeometryPod (entity table) and TechRulesOpaque.
_STA_CHUNKS = (0x1, 0x5, 0x6, 0x8, 0x9, 0xB, 0x1001)


def _validate_sta_bundle(path: Path) -> BinaryV3Toc:
    try:
        toc = inspect_binary_v3(path)
    except (OSError, ValueError) as error:
        raise ValueError(f"Invalid STA Binary v3 bundle {path}: {error}") from error
    if toc.domain != BUNDLE_DOMAIN:
        raise ValueError(f"STA requires a self-contained Binary v3 bundle: {path}")
    for kind in _STA_CHUNKS:
        if not toc.has_chunk(kind):
            raise ValueError(
                f"Invalid STA Binary v3 bundle {path}: missing or invalid chunk {kind:#x}"
            )
    return toc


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
        reuse_liberty=True,
        max_paths=job.max_paths,
        corner=job.corner,
    )
    analysis_event("corner_completed", "run sta", context)


@dataclass(frozen=True)
class StaSource:
    design: DesignInputSpec
    initial_memory_mb: float = 0.0


def _sta_source(design: DesignInputSpec) -> StaSource:
    if design.bundle_path is None:
        return StaSource(design)
    toc = _validate_sta_bundle(design.bundle_path)
    raw_mb = sum(toc.chunks[kind].raw_bytes for kind in _STA_CHUNKS) / 1024**2
    return StaSource(design, 4 * raw_mb)


def run_staged_sta(
    workspace: Workspace,
    step: EccStep,
    jobs: list[StaCornerJob],
    workers: int,
    source: StaSource | None = None,
) -> None:
    data_dir = require_path(step.data.dir, "STA data directory")
    data_dir.mkdir(parents=True, exist_ok=True)
    require_path(step.log.dir, "STA log directory").mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="ecc-sta-", dir=data_dir) as directory:
        if source is None:
            source = _sta_source(require_design_input(workspace, step, netlist_only=True))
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
            source.design,
            run_timing_corner,
            staged,
            workers,
            lambda: check_cancelled(workspace),
            initial_memory_mb=source.initial_memory_mb,
        )
        for job, task in zip(jobs, staged, strict=True):
            for staged_dir, destination in (
                (task.report_dir, job.report_dir),
                (task.feature_dir, job.feature_dir),
            ):
                for artifact in staged_dir.iterdir():
                    if artifact.is_file():
                        copy_sta_artifact(artifact, destination)


@dataclass(frozen=True)
class _LayoutJob:
    work_dir: Path
    feature_dir: Path
    log_path: Path
    label: str
    liberty_key: tuple[str, ...] = ()

    @property
    def supervision(self) -> Corner:
        return Corner("sta", self.label)


def _run_layout_job(workspace, step, bundle, label, handler):
    log = require_path(step.log.dir, "STA log directory") / f"sta-{label}.log"
    job = _LayoutJob(
        require_path(step.data.dir, "STA data directory"),
        require_path(step.feature.dir, "STA feature directory"),
        log,
        label,
    )
    run_corner_pool(
        DesignInputSpec("", bundle_path=bundle),
        handler,
        [job],
        1,
        lambda: check_cancelled(workspace),
    )


def _export_timing_summary(destination, module, job):
    if not module.feature_sammry(json_path=destination):
        raise RuntimeError("Cannot export current EccDB IO-cell count for signoff SDC")


def _bundle_timing_summary(workspace, step, bundle: Path, destination: Path) -> None:
    if summary := reusable_db_summary(step, bundle):
        copy_design_file(summary, destination)
        return
    # A native summary materializes the full layout, so keep it out of the STA parent.
    _run_layout_job(
        workspace, step, bundle, "timing-context", partial(_export_timing_summary, destination)
    )


def _publish_layout(directory, parameters, step, module, job):
    from chipcompiler.replay.capture import capture_native

    workspace = Workspace(directory=directory, parameters=parameters)
    if os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") != "1":
        capture_native(module)
    if not write_data(workspace, step, module, reuse_inputs=True, feature_step=False):
        raise RuntimeError(f"Failed to publish STA layout for {step.input.db}")


def publish_sta_layout(workspace, step, bundle):
    # Keep the parent observer and cancellation event out of the spawned child.
    handler = partial(_publish_layout, workspace.directory, workspace.parameters, step)
    _run_layout_job(workspace, step, bundle, "layout", handler)
    return persist_layout_parameters(workspace, step, json_read(step.feature.db or ""))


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
        try:
            bundle = existing_input_bundle(step)
            if ecc_module is None and bundle is not None:
                from chipcompiler.replay.capture import capture_native

                source = _sta_source(
                    DesignInputSpec(
                        workspace.config.get("db") or "", bundle_path=bundle, netlist_only=True
                    )
                )
                if os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") == "1":
                    capture_native(ECCToolsModule())
                prepare_loaded_context(
                    workspace,
                    step,
                    None,
                    export_summary=partial(_bundle_timing_summary, workspace, step, bundle),
                )
                return run_prepared_sta(
                    workspace,
                    step,
                    None,
                    items,
                    workers,
                    source=source,
                    save_outputs=partial(publish_sta_layout, workspace, step, bundle),
                )

            module = get_eda_instance(workspace, step, ecc_module)
            if module is None:
                return False
            if ecc_module is None:
                try:
                    return run_prepared_sta(workspace, step, module, items, workers)
                finally:
                    module.close()

            with corner_design_input(
                workspace, step, module, netlist_only=True, live=True
            ) as design:
                return run_prepared_sta(
                    workspace, step, module, items, workers, source=_sta_source(design)
                )
        except MissingPathError:
            return False

    return run_sta_attempt(step, execute, workspace=workspace)
