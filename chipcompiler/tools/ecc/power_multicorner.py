"""Multi-corner iPW power analysis orchestration."""

import logging
import os
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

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
    emit_corner_progress,
    isolated_corner_module,
    run_corner_processes,
)
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.execution.constraints import step_tcl_path
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.tools.ecc.metrics import build_metrics_power
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.power.publication import (
    discard_power_artifacts,
    publish_power_dataset,
    publish_power_report,
    write_power_step_artifact,
    write_power_summary,
)
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from chipcompiler.utility.compressed_io import link_or_copy_atomic

CornerRunner = Callable[[list[tuple], int, Callable[[], None]], None]


def _corner_key(item: dict) -> tuple[str, str]:
    return (str(item["corner"]), str(item["rcx_corner"]))


def _corner_label(item: dict) -> str:
    return f"{item['corner']}_{temperature_token(item['temperature'])}/{item['rcx_corner']}"


def _mark_incomplete(sub_flow) -> bool:
    sub_flow.update_step(
        step_name=EccSubFlowEnum.run_power_analysis.value,
        state=StateEnum.Imcomplete,
    )
    return False


def _validate_signoff_item(workspace: Workspace, item: dict) -> bool:
    corner = item["corner"]
    rc = item["rcx_corner"]
    spef_file = item["spef_file"]
    liberty_files = item["liberty_files"]
    if not os.path.exists(spef_file):
        workspace.logger.error("Power SPEF does not exist for %s/%s: %s", corner, rc, spef_file)
        return False
    missing_liberty_files = [lib_path for lib_path in liberty_files if not os.path.exists(lib_path)]
    if not liberty_files or missing_liberty_files:
        workspace.logger.error(
            "Power liberty does not exist for %s/%s: %s; missing: %s",
            corner,
            rc,
            liberty_files,
            missing_liberty_files,
        )
        return False
    return True


def _run_ipw_once(
    log_error: Callable[[str], None],
    ecc_module: ECCToolsModule,
    *,
    output_dir: str | Path,
    lib_paths: list[str],
    sdc_path: str | Path,
    spef_path: str,
    replay_geometry_dir: str = "",
    thread_number: int | None = None,
) -> Path | None:
    if not ecc_module.init_pw(
        output_dir=output_dir,
        lib_paths=lib_paths,
        sdc_path=sdc_path,
        spef_path=spef_path,
        replay_geometry_dir=replay_geometry_dir,
        thread_number=thread_number,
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


def _power_corner_worker(db_config: str, snapshot: Path, job: dict, log_path: Path) -> None:
    """Run one non-nominal iPW corner in a spawned process so the OS reclaims C++ state."""
    with isolated_corner_module(
        db_config, snapshot, job["work_dir"], job["feature_dir"], log_path
    ) as module:
        if (
            _run_ipw_once(
                logging.getLogger(__name__).error,
                module,
                output_dir=job["output_dir"],
                lib_paths=job["lib_paths"],
                sdc_path=job["sdc_path"],
                spef_path=job["spef_file"],
                thread_number=job["thread_number"],
            )
            is None
        ):
            raise RuntimeError("Power worker failed during iPW analysis")


def run_power_corner_processes(jobs: list[tuple], workers: int, check: Callable[[], None]) -> None:
    """Run power corner jobs through the shared isolated corner runner."""
    if not jobs:
        check()
        return
    run_corner_processes(
        _power_corner_worker, jobs, workers, check, completed_offset=1, total_corners=len(jobs) + 1
    )


def _publish_corner_outputs(
    *,
    data_dir: str | Path,
    source_report: Path | None = None,
    report_root: str | Path | None,
    feature_root: str | Path,
    corner: str,
    temperature: int | float | str,
    rc: str,
    payload: dict,
) -> None:
    corner_report_dir = sta_artifact_directory(report_root, corner, temperature, rc)
    if corner_report_dir is not None:
        target = corner_report_dir / STA_POWER_REPORT_FILENAME
        if source_report is not None:
            link_or_copy_atomic(source_report, target)
        else:
            publish_power_report(data_dir, target)
    corner_feature_dir = sta_artifact_directory(feature_root, corner, temperature, rc)
    if corner_feature_dir is not None:
        write_power_summary(corner_feature_dir, payload)


def _corner_job(
    workspace: Workspace, step: EccStep, item: dict, data_dir: Path
) -> tuple[dict, Path]:
    work_dir = data_dir / "work"
    feature_dir = data_dir / "feature"
    corner, rc = item["corner"], item["rcx_corner"]
    log_dir = step.log.dir
    log_path = (
        Path(log_dir) / f"pw-corner-{corner}_{temperature_token(item['temperature'])}_{rc}.log"
        if log_dir
        else data_dir / "pw-corner.log"
    )
    for directory in (work_dir, feature_dir, log_path.parent):
        directory.mkdir(parents=True, exist_ok=True)
    job = {
        "corner_label": _corner_label(item),
        "supervision": Corner("power", str(corner), str(rc), str(item["temperature"])),
        "work_dir": work_dir,
        "feature_dir": feature_dir,
        "output_dir": data_dir,
        "lib_paths": list(item["liberty_files"]),
        "sdc_path": step_tcl_path(workspace, step, corner=corner, rc=rc) or "",
        "spef_file": item["spef_file"],
    }
    return job, log_path


def _run_corner_analyses(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    *,
    nominal_item: dict,
    nominal_data_dir: str | Path,
    staging_root: Path,
    corner_plan: list[tuple[dict, Path]],
    replay_geometry_dir: str,
    run_corners_fn: CornerRunner,
) -> Path | None:
    """Run the nominal corner in-process and the rest through the injected corner runner.

    Raw outputs stay in staging data directories; nothing is published here.
    """

    def check() -> None:
        check_cancelled(workspace)

    nominal_sdc = (
        step_tcl_path(workspace, step, corner=nominal_item["corner"], rc=nominal_item["rcx_corner"])
        or ""
    )
    with ExitStack() as stack:
        tasks: list[tuple] = []
        workers = min(corner_workers(workspace), max(1, len(corner_plan)))
        if corner_plan:
            staging_root.mkdir(parents=True, exist_ok=True)
            snapshot = (
                Path(stack.enter_context(TemporaryDirectory(prefix="ecc-pw-", dir=staging_root)))
                / "design.edb"
            )
            from chipcompiler.utility.compressed_io import link_or_copy_atomic
            from chipcompiler.utility.threads import thread_budget

            from .artifact_reuse import existing_input_bundle

            source = existing_input_bundle(step)
            if source is not None and ecc_module.loaded_from_bundle(source):
                link_or_copy_atomic(source, snapshot)
            else:
                ecc_module.save_data(snapshot)
            if not ecc_module.is_db_data_exists(snapshot):
                workspace.logger.error("Power analysis database snapshot is incomplete")
                return None
            db_config = os.fspath(workspace.config.get("db", ""))
            for item, data_dir in corner_plan:
                job, log_path = _corner_job(workspace, step, item, data_dir)
                job["thread_number"] = max(1, thread_budget(default=128) // workers)
                tasks.append((db_config, snapshot, job, log_path))

        check()
        total = len(tasks) + 1
        label = _corner_label(nominal_item)
        emit_corner_progress(0, total, active=[label])
        started = time.monotonic()
        nominal_dataset = _run_ipw_once(
            workspace.logger.error,
            ecc_module,
            output_dir=nominal_data_dir,
            lib_paths=nominal_item["liberty_files"],
            sdc_path=nominal_sdc,
            spef_path=nominal_item["spef_file"],
            replay_geometry_dir=replay_geometry_dir,
        )
        if nominal_dataset is None:
            return None
        emit_corner_progress(1, total, latest=label, elapsed_s=time.monotonic() - started)
        run_corners_fn(tasks, workers, check)
    return nominal_dataset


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
    run_corners_fn: CornerRunner,
) -> bool:
    """Run iPW across all configured signoff corners while preserving nominal artifacts.

    Corners run into raw staging data; artifacts are published only after every corner
    succeeded, and every published artifact is discarded again if anything fails.
    """
    if not signoff_items:
        workspace.logger.error("No signoff STA items found for power analysis")
        return _mark_incomplete(sub_flow)

    if nominal_item is None:
        workspace.logger.error("No TYP/TYPICAL signoff STA item found for power analysis")
        return _mark_incomplete(sub_flow)

    if not workspace.pdk.sdc or not os.path.exists(workspace.pdk.sdc):
        workspace.logger.error("Power SDC does not exist: %s", workspace.pdk.sdc)
        return _mark_incomplete(sub_flow)

    for item in signoff_items:
        if not _validate_signoff_item(workspace, item):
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
    nominal_key = _corner_key(nominal_item)
    corner_plan: list[tuple[dict, Path]] = []
    for item in signoff_items:
        if _corner_key(item) == nominal_key:
            continue
        corner_data_dir = sta_artifact_directory(
            pw_corners_root, item["corner"], item["temperature"], item["rcx_corner"]
        )
        if corner_data_dir is None:
            workspace.logger.error(
                "Power analysis corner directory is not configured for %s/%s",
                item["corner"],
                item["rcx_corner"],
            )
            return _mark_incomplete(sub_flow)
        corner_plan.append((item, corner_data_dir))

    # Replay owns its spatial power evidence even when layout snapshots are disabled.
    geometry_dir = step.output.dir / "geometry" if step.output.dir else step.output.geometry
    replay_geometry_dir = (
        str(geometry_dir / "power")
        if geometry_dir and os.environ.get("ECC_REPLAY_CAPTURE_DIR")
        else ""
    )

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
            nominal_dataset = _run_corner_analyses(
                workspace,
                step,
                ecc_module,
                nominal_item=nominal_item,
                nominal_data_dir=power_data_dir,
                staging_root=data_root,
                corner_plan=corner_plan,
                replay_geometry_dir=replay_geometry_dir,
                run_corners_fn=run_corners_fn,
            )
        except Exception:
            analysis_event("power_analysis_failed", "run power analysis")
            raise
        if nominal_dataset is None:
            analysis_event("power_analysis_failed", "run power analysis")
            return False
        analysis_event("power_analysis_completed", "run power analysis")

        corner_dirs = {_corner_key(item): data_dir for item, data_dir in corner_plan}
        try:
            nominal_summary, nominal_payload = parse_power_summary(power_data_dir)
            nominal_details = power_details(nominal_summary)
            corner_entries = [
                {
                    "corner": item["corner"],
                    "rc": item["rcx_corner"],
                    "temp": item["temperature"],
                    "spef_used": item["spef_file"],
                    "power_summary": (
                        nominal_payload
                        if _corner_key(item) == nominal_key
                        else parse_power_summary_payload(corner_dirs[_corner_key(item)])
                    ),
                }
                for item in signoff_items
            ]
            publish_power_dataset(
                nominal_dataset,
                Path(power_feature_dir).parent / "output",
                compress=True,
            )
            published = publish_power_report(power_data_dir, power_report_path)
            write_power_summary(power_feature_dir, nominal_payload)
            for item, entry in zip(signoff_items, corner_entries, strict=True):
                key = _corner_key(item)
                _publish_corner_outputs(
                    data_dir=corner_dirs.get(key, power_data_dir),
                    source_report=published if key == nominal_key else None,
                    report_root=step.report.dir,
                    feature_root=power_feature_dir,
                    corner=item["corner"],
                    temperature=item["temperature"],
                    rc=item["rcx_corner"],
                    payload=entry["power_summary"],
                )
            write_power_step_artifact(
                power_feature_dir,
                {
                    "schema_version": 1,
                    "step": StepEnum.POWER_ANALYSIS.value,
                    "corner": nominal_item["corner"],
                    "rc": nominal_item["rcx_corner"],
                    "temp": nominal_item["temperature"],
                    "spef_used": nominal_item["spef_file"],
                    "vcd_used": None,
                    "power_summary": nominal_payload,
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
    return finalize_save_stage(
        sub_flow,
        saved=saved,
        on_saved=lambda: run_analysis_fn(workspace=workspace, step=step, subflow=sub_flow),
    )
