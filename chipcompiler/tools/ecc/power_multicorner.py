"""Multi-corner iPW power analysis orchestration."""

import logging
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.analysis.qor.power import (
    aggregate_worst_case_power,
    parse_power_summary,
    parse_power_summary_payload,
    power_details,
)
from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.data.artifacts.names import STA_POWER_REPORT_FILENAME, temperature_token
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.corner_runner import (
    check_cancelled,
    corner_workers,
    run_corner_pool,
    serial_corners,
)
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.design_input import DesignInputSpec, require_design_input
from chipcompiler.tools.ecc.execution.constraints import step_tcl_path
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.tools.ecc.metrics import build_metrics_power
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.power.publication import (
    discard_power_artifacts,
    publish_power_dataset,
    publish_power_map_displays,
    publish_power_report,
    write_power_step_artifact,
    write_power_summary,
)
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from chipcompiler.utility.compressed_io import link_or_copy_atomic


@dataclass(frozen=True)
class PowerCornerJob:
    corner: str
    rc: str
    temperature: int | float | str
    output_dir: Path
    log_path: Path
    liberty_key: tuple[str, ...]
    sdc_path: Path
    spef_path: str
    is_nominal: bool
    replay_geometry_dir: str

    @property
    def supervision(self) -> Corner:
        return Corner("power", self.corner, self.rc, str(self.temperature))

    @property
    def work_dir(self) -> Path:
        return self.output_dir / "work"

    @property
    def feature_dir(self) -> Path:
        return self.output_dir / "feature"

    @property
    def label(self) -> str:
        return f"{self.corner}_{temperature_token(self.temperature)}/{self.rc}"


def _mark_incomplete(sub_flow) -> bool:
    sub_flow.update_step(
        step_name=EccSubFlowEnum.run_power_analysis.value,
        state=StateEnum.Imcomplete,
    )
    return False


def _prepare_power_jobs(
    workspace: Workspace,
    step: EccStep,
    items: list[dict],
    nominal_index: int,
    nominal_dir: Path,
    corners_root: Path,
    replay_geometry_dir: str,
) -> list[PowerCornerJob]:
    jobs = []
    scenarios = set()
    destinations = set()
    logs = set()
    for index, item in enumerate(items):
        corner, rc, temp = item["corner"], item["rcx_corner"], item["temperature"]
        spef = item["spef_file"]
        libs = item["liberty_files"]
        if not os.path.isfile(spef):
            workspace.logger.error("Power SPEF does not exist for %s/%s: %s", corner, rc, spef)
            return []
        missing = [path for path in libs if not os.path.isfile(path)]
        if not libs or missing:
            workspace.logger.error(
                "Power liberty does not exist for %s/%s: %s; missing: %s", corner, rc, libs, missing
            )
            return []
        destination = sta_artifact_directory(corners_root, corner, temp, rc)
        assert destination is not None  # corners_root is a configured path.
        nominal = index == nominal_index
        output = nominal_dir if nominal else destination
        log_path = (
            Path(step.log.dir) / f"pw-corner-{destination.parent.name}_{destination.name}.log"
            if step.log.dir
            else output / "pw-corner.log"
        )
        if (
            (corner, rc) in scenarios
            or destination in destinations
            or (not nominal and output == nominal_dir)
            or log_path in logs
        ):
            workspace.logger.error("Duplicate power corner: %s/%s", corner, rc)
            return []
        scenarios.add((corner, rc))
        destinations.add(destination)
        logs.add(log_path)
        sdc = step_tcl_path(workspace, step, corner=corner, rc=rc)
        if sdc is None or not sdc.is_file():
            workspace.logger.error("Power SDC does not exist for %s/%s: %s", corner, rc, sdc)
            return []
        jobs.append(
            PowerCornerJob(
                corner=corner,
                rc=rc,
                temperature=temp,
                output_dir=output,
                log_path=log_path,
                liberty_key=tuple(libs),
                sdc_path=sdc,
                spef_path=spef,
                is_nominal=nominal,
                replay_geometry_dir=replay_geometry_dir if nominal else "",
            )
        )
    return jobs


def _run_ipw_once(
    log_error: Callable[[str], None],
    ecc_module: ECCToolsModule,
    *,
    output_dir: str | Path,
    lib_paths: list[str],
    sdc_path: str | Path,
    spef_path: str,
    replay_geometry_dir: str = "",
) -> Path | None:
    if not ecc_module.init_pw(
        output_dir=output_dir,
        lib_paths=lib_paths,
        sdc_path=sdc_path,
        spef_path=spef_path,
        replay_geometry_dir=replay_geometry_dir,
    ):
        log_error("Failed to initialize power analysis")
        return None

    try:
        dataset = ecc_module.run_pw()
        if not dataset:
            log_error("Power analysis failed")
            return None
        return Path(os.fspath(dataset))
    finally:
        ecc_module.destroy_pw()


def run_synthesis_power(
    workspace: Workspace,
    ecc_module: ECCToolsModule,
    data_dir: Path,
    sdc_path: Path,
    report_dir: Path,
    feature_dir: Path,
) -> None:
    """Estimate power on the mapped netlist already loaded for synthesis STA."""
    data_dir.mkdir(parents=True, exist_ok=True)
    dataset = _run_ipw_once(
        workspace.logger.warning,
        ecc_module,
        output_dir=data_dir,
        lib_paths=[str(path) for path in workspace.pdk.libs],
        sdc_path=sdc_path,
        spef_path="",
    )
    if dataset is not None:
        payload = parse_power_summary_payload(data_dir)
        publish_power_report(data_dir, report_dir / STA_POWER_REPORT_FILENAME)
        write_power_summary(feature_dir, payload)


def _run_power_job(
    module: ECCToolsModule, job: PowerCornerJob, log_error: Callable[[str], None]
) -> Path | None:
    return _run_ipw_once(
        log_error,
        module,
        output_dir=job.output_dir,
        lib_paths=list(job.liberty_key),
        sdc_path=job.sdc_path,
        spef_path=job.spef_path,
        replay_geometry_dir=job.replay_geometry_dir,
    )


def _power_corner_worker(module: ECCToolsModule, job: PowerCornerJob) -> Path:
    dataset = _run_power_job(module, job, logging.getLogger(__name__).error)
    if dataset is None:
        raise RuntimeError("Power worker failed during iPW analysis")
    return dataset


def run_power_corner_processes(
    design_input: DesignInputSpec,
    jobs: list[PowerCornerJob],
    workers: int,
    check: Callable[[], None],
) -> list[Path]:
    return run_corner_pool(design_input, _power_corner_worker, jobs, workers, check)


def _run_corner_analyses(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    jobs: list[PowerCornerJob],
    nominal_index: int,
) -> Path | None:
    """Stage every corner and return only the nominal dataset for publication."""

    def check() -> None:
        check_cancelled(workspace)

    for job in jobs:
        for directory in (job.work_dir, job.feature_dir, job.log_path.parent):
            directory.mkdir(parents=True, exist_ok=True)
    workers = corner_workers(workspace)
    if workers > 1 and len(jobs) > 1:
        results = run_power_corner_processes(
            require_design_input(workspace, step), jobs, workers, check
        )
        return results[nominal_index]

    nominal_dataset = None
    try:
        for job in serial_corners(sorted(jobs, key=lambda job: not job.is_nominal), check):
            ecc_module.update_step_paths(output_dir=job.work_dir, feature_dir=job.feature_dir)
            dataset = _run_power_job(ecc_module, job, workspace.logger.error)
            if dataset is None:
                return None
            if job.is_nominal:
                nominal_dataset = dataset
        return nominal_dataset
    finally:
        ecc_module.update_step_paths(
            output_dir=step.data.dir or "", feature_dir=step.feature.dir or ""
        )


def _publish_corner_outputs(
    job: PowerCornerJob, step: EccStep, published: Path, payload: dict
) -> None:
    report = sta_artifact_directory(step.report.dir, job.corner, job.temperature, job.rc)
    if report is not None:
        target = report / STA_POWER_REPORT_FILENAME
        if job.is_nominal:
            link_or_copy_atomic(published, target)
        else:
            publish_power_report(job.output_dir, target)
    feature = sta_artifact_directory(step.feature.dir, job.corner, job.temperature, job.rc)
    if feature is not None:
        write_power_summary(feature, payload)


def run_multicorner_power_analysis(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    *,
    sub_flow,
    signoff_items: list[dict],
    nominal_item: dict | None,
    save_data_fn: Callable[..., bool],
    run_analysis_fn: Callable[..., None],
) -> bool:
    """Publish only after every corner succeeds; discard partial output on failure."""
    if step.feature.dir:
        shutil.rmtree(Path(step.feature.dir) / "power_map", ignore_errors=True)

    if not signoff_items:
        workspace.logger.error("No signoff STA items found for power analysis")
        return _mark_incomplete(sub_flow)
    if nominal_item is None:
        workspace.logger.error("No TYP/TYPICAL signoff STA item found for power analysis")
        return _mark_incomplete(sub_flow)
    if not workspace.pdk.sdc or not os.path.isfile(workspace.pdk.sdc):
        workspace.logger.error("Power SDC does not exist: %s", workspace.pdk.sdc)
        return _mark_incomplete(sub_flow)

    power_data_dir = (step.data.steps or {}).get(StepEnum.POWER_ANALYSIS.value, "")
    if not power_data_dir:
        workspace.logger.error("Power analysis data directory is not configured")
        return _mark_incomplete(sub_flow)
    power_feature_dir = step.feature.dir
    if not power_feature_dir:
        workspace.logger.error("Power analysis feature directory is not configured")
        return _mark_incomplete(sub_flow)
    power_report_path = step.report.step
    if power_report_path is None:
        workspace.logger.error("Power analysis report path is not configured")
        return _mark_incomplete(sub_flow)

    data_root = Path(step.data.dir) if step.data.dir else Path(power_data_dir).parent
    pw_corners_root = data_root / "pw_corners"
    # Replay owns its spatial power evidence even when layout snapshots are disabled.
    geometry_dir = step.output.dir / "geometry" if step.output.dir else step.output.geometry
    replay_geometry_dir = (
        str(Path(power_data_dir) / "power_geometry")
        if os.environ.get("ECC_REPLAY_CAPTURE_DIR")
        else ""
    )
    nominal_index = signoff_items.index(nominal_item)
    jobs = _prepare_power_jobs(
        workspace,
        step,
        signoff_items,
        nominal_index,
        Path(power_data_dir),
        pw_corners_root,
        replay_geometry_dir,
    )
    if not jobs:
        return _mark_incomplete(sub_flow)

    def discard() -> None:
        discard_power_artifacts(
            power_data_dir,
            power_feature_dir,
            power_report_path,
            geometry_dir,
            corners_data_dir=pw_corners_root,
            report_dir=step.report.dir,
        )

    from chipcompiler.replay.events import analysis_event

    discard()
    succeeded = False
    try:
        analysis_event("power_analysis_started", "run power analysis")
        try:
            nominal_dataset = _run_corner_analyses(workspace, step, ecc_module, jobs, nominal_index)
        except Exception:
            analysis_event("power_analysis_failed", "run power analysis")
            raise
        if nominal_dataset is None:
            analysis_event("power_analysis_failed", "run power analysis")
            return False
        analysis_event("power_analysis_completed", "run power analysis")

        try:
            nominal_summary, nominal_payload = parse_power_summary(power_data_dir)
            nominal_details = power_details(nominal_summary)
            corner_entries = [
                {
                    "corner": job.corner,
                    "rc": job.rc,
                    "temp": job.temperature,
                    "spef_used": job.spef_path,
                    "power_summary": (
                        nominal_payload
                        if job.is_nominal
                        else parse_power_summary_payload(job.output_dir)
                    ),
                }
                for job in jobs
            ]
            publish_power_dataset(
                nominal_dataset,
                Path(power_feature_dir).parent / "output",
                compress=True,
            )
            published = publish_power_report(power_data_dir, power_report_path)
            write_power_summary(power_feature_dir, nominal_payload)
            for job, entry in zip(jobs, corner_entries, strict=True):
                _publish_corner_outputs(job, step, published, entry["power_summary"])
            write_power_step_artifact(
                power_feature_dir,
                {
                    "schema_version": 1,
                    "step": StepEnum.POWER_ANALYSIS.value,
                    **corner_entries[nominal_index],
                    "vcd_used": None,
                    **nominal_details,
                    "corners": corner_entries,
                    "worst_case": aggregate_worst_case_power(corner_entries),
                },
            )
        except (OSError, ValueError) as error:
            workspace.logger.error("Power analysis artifact publication failed: %s", error)
            return False

        if build_metrics_power(workspace, step) is None:
            workspace.logger.error("Failed to save power QoR metrics")
            return False
        succeeded = True
    finally:
        if not succeeded:
            discard()
            _mark_incomplete(sub_flow)

    sub_flow.update_step(
        step_name=EccSubFlowEnum.run_power_analysis.value,
        state=StateEnum.Success,
    )

    saved = save_data_fn(workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False)
    if saved and step.output.geometry is not None:
        try:
            publish_power_map_displays(power_data_dir, power_feature_dir)
        except OSError as error:
            shutil.rmtree(Path(power_feature_dir) / "power_map", ignore_errors=True)
            workspace.logger.error("Power map display publication failed: %s", error)
            saved = False
    return finalize_save_stage(
        sub_flow,
        saved=saved,
        on_saved=lambda: run_analysis_fn(workspace=workspace, step=step, subflow=sub_flow),
    )
