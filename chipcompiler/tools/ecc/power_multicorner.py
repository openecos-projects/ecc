"""Multi-corner iPW power analysis orchestration."""

import multiprocessing
import os
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data import EccStep, StateEnum, StepEnum, StepMetrics, Workspace
from chipcompiler.engine.worker import arm_parent_death_signal as _arm_parent_death_signal
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.tools.ecc.metrics import save_step_metrics
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.power_artifacts import (
    _power_details,
    aggregate_worst_case_power,
    discard_power_artifacts,
    parse_power_summary,
    parse_power_summary_payload,
    power_step_path,
    publish_power_report,
    write_power_step_artifact,
    write_power_summary,
)
from chipcompiler.tools.ecc.sta_qor import (
    STA_POWER_REPORT_FILENAME,
    read_power_step_summary_json,
    sta_artifact_directory,
    sta_power_summary_payload,
    temperature_token,
)
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from chipcompiler.tools.ecc.timing_constraints import step_tcl_path
from chipcompiler.utility.log import redirect_stdio_to_file


def _item_temperature(item: dict) -> int | float | str:
    temperature = item.get("temperature")
    if temperature is not None:
        return temperature
    return 25 if item.get("corner") == "TYP" else "unknown"


def _corner_key(item: dict) -> tuple[str, str]:
    return (str(item["corner"]), str(item["rcx_corner"]))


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
    workspace: Workspace,
    ecc_module: ECCToolsModule,
    *,
    output_dir: str | Path,
    lib_paths: list[str],
    sdc_path: str | Path,
    spef_path: str,
    replay_geometry_dir: str = "",
) -> bool:
    if not ecc_module.init_pw(
        output_dir=output_dir,
        lib_paths=lib_paths,
        sdc_path=sdc_path,
        spef_path=spef_path,
        replay_geometry_dir=replay_geometry_dir,
    ):
        workspace.logger.error("Failed to initialize power analysis")
        return False

    try:
        if not ecc_module.run_pw():
            workspace.logger.error("Power analysis failed")
            return False
    finally:
        ecc_module.destroy_pw()
    return True


def _power_corner_worker(
    db_config: str,
    snapshot: Path,
    work_dir: Path,
    feature_dir: Path,
    output_dir: Path,
    lib_paths: list[str],
    sdc_path: str,
    spef_path: str,
    log_path: Path,
) -> None:
    from chipcompiler.replay.capture import anchor_native_capture

    _arm_parent_death_signal()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    redirect_stdio_to_file(str(log_path))
    anchor_native_capture()
    module = ECCToolsModule()
    try:
        module.init_config(db_config, work_dir, feature_dir)
        if not module.load_data(snapshot):
            raise RuntimeError("Power worker failed to load candidate database snapshot")
        if not module.init_pw(
            output_dir=output_dir,
            lib_paths=lib_paths,
            sdc_path=sdc_path,
            spef_path=spef_path,
        ):
            raise RuntimeError("Power worker failed to initialize power analysis")
        try:
            if not module.run_pw():
                raise RuntimeError("Power worker failed during run_pw")
        finally:
            module.destroy_pw()
    finally:
        module.close()


def _run_ipw_subprocess(
    workspace: Workspace,
    *,
    db_config: str,
    snapshot: Path,
    corner: str,
    rc: str,
    output_dir: Path,
    lib_paths: list[str],
    sdc_path: str | Path,
    spef_path: str,
    log_path: Path,
) -> bool:
    """Run one non-nominal iPW corner in a spawned process so OS reclaims C++ state."""
    work_dir = output_dir / "work"
    feature_dir = output_dir / "feature"
    work_dir.mkdir(parents=True, exist_ok=True)
    feature_dir.mkdir(parents=True, exist_ok=True)

    context = multiprocessing.get_context("spawn")
    process = context.Process(
        target=_power_corner_worker,
        args=(
            db_config,
            snapshot,
            work_dir,
            feature_dir,
            output_dir,
            list(lib_paths),
            os.fspath(sdc_path),
            spef_path,
            log_path,
        ),
    )
    try:
        process.start()
        process.join()
        exitcode = process.exitcode
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()
        process.close()

    if exitcode != 0:
        workspace.logger.error(
            "Power analysis corner %s/%s worker exited with %s; log: %s",
            corner,
            rc,
            exitcode,
            log_path,
        )
        return False
    return True


def _publish_corner_outputs(
    *,
    data_dir: str | Path,
    report_root: str | Path | None,
    feature_root: str | Path,
    corner: str,
    temperature: int | float | str,
    rc: str,
    summary_payload: dict | None = None,
) -> dict:
    payload = (
        summary_payload if summary_payload is not None else parse_power_summary_payload(data_dir)
    )
    corner_report_dir = sta_artifact_directory(report_root, corner, temperature, rc)
    if corner_report_dir is not None:
        publish_power_report(data_dir, corner_report_dir / STA_POWER_REPORT_FILENAME)
    corner_feature_dir = sta_artifact_directory(feature_root, corner, temperature, rc)
    if corner_feature_dir is not None:
        write_power_summary(corner_feature_dir, payload)
    return payload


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
    """Run iPW across all configured signoff corners while preserving nominal artifacts."""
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
    corner_dirs: list[Path] = []
    for item in signoff_items:
        temp = _item_temperature(item)
        for root in (step.report.dir, power_feature_dir):
            corner_dir = sta_artifact_directory(root, item["corner"], temp, item["rcx_corner"])
            if corner_dir is not None:
                corner_dirs.append(corner_dir)

    # Replay owns its spatial power evidence even when layout snapshots are disabled.
    geometry_dir = step.output.dir / "geometry" if step.output.dir else step.output.geometry
    discard_power_artifacts(
        power_data_dir,
        power_feature_dir,
        power_report_path,
        geometry_dir,
        corners_data_dir=pw_corners_root,
        corner_dirs=corner_dirs,
    )

    nominal_key = _corner_key(nominal_item)
    nominal_temp = _item_temperature(nominal_item)
    nominal_sdc = (
        step_tcl_path(workspace, step, corner=nominal_item["corner"], rc=nominal_item["rcx_corner"])
        or ""
    )
    replay_geometry_dir = (
        str(geometry_dir / "power")
        if geometry_dir and os.environ.get("ECC_REPLAY_CAPTURE_DIR")
        else ""
    )

    from chipcompiler.replay.events import analysis_event

    has_extra_corners = any(_corner_key(item) != nominal_key for item in signoff_items)
    use_subprocess = isinstance(ecc_module, ECCToolsModule) and has_extra_corners
    db_config = os.fspath(workspace.config.get("db", ""))

    with ExitStack() as stack:
        snapshot: Path | None = None
        if use_subprocess:
            data_root.mkdir(parents=True, exist_ok=True)
            snapshot_root = Path(
                stack.enter_context(TemporaryDirectory(prefix="agent-pw-", dir=data_root))
            )
            snapshot = snapshot_root / "snapshot"
            ecc_module.save_data(snapshot)
            if not ecc_module.is_db_data_exists(snapshot):
                workspace.logger.error("Power analysis database snapshot is incomplete")
                return _mark_incomplete(sub_flow)

        analysis_event("power_analysis_started", "run power analysis")
        if not _run_ipw_once(
            workspace,
            ecc_module,
            output_dir=power_data_dir,
            lib_paths=nominal_item["liberty_files"],
            sdc_path=nominal_sdc,
            spef_path=nominal_item["spef_file"],
            replay_geometry_dir=replay_geometry_dir,
        ):
            analysis_event("power_analysis_failed", "run power analysis")
            return _mark_incomplete(sub_flow)

        try:
            published = publish_power_report(power_data_dir, power_report_path)
            nominal_summary, nominal_payload = parse_power_summary(
                power_data_dir, report_path=published
            )
            nominal_details = _power_details(nominal_summary)
            write_power_summary(power_feature_dir, nominal_payload)
            _publish_corner_outputs(
                data_dir=power_data_dir,
                report_root=step.report.dir,
                feature_root=power_feature_dir,
                corner=nominal_item["corner"],
                temperature=nominal_temp,
                rc=nominal_item["rcx_corner"],
                summary_payload=nominal_payload,
            )
        except (FileNotFoundError, OSError, ValueError) as error:
            workspace.logger.error("Power analysis artifact publication failed: %s", error)
            analysis_event("power_analysis_failed", "run power analysis")
            return _mark_incomplete(sub_flow)

        corner_entries: list[dict] = []
        for item in signoff_items:
            corner = item["corner"]
            rc = item["rcx_corner"]
            temp = _item_temperature(item)
            spef_file = item["spef_file"]

            if _corner_key(item) == nominal_key:
                corner_payload = nominal_payload
            else:
                corner_data_dir = sta_artifact_directory(pw_corners_root, corner, temp, rc)
                if corner_data_dir is None:
                    workspace.logger.error(
                        "Power analysis corner directory is not configured for %s/%s", corner, rc
                    )
                    analysis_event("power_analysis_failed", "run power analysis")
                    return _mark_incomplete(sub_flow)
                corner_sdc = step_tcl_path(workspace, step, corner=corner, rc=rc) or ""
                if use_subprocess:
                    assert snapshot is not None
                    log_dir = step.log.dir
                    log_path = (
                        Path(log_dir) / f"pw-corner-{corner}_{temperature_token(temp)}_{rc}.log"
                        if log_dir
                        else corner_data_dir / "pw-corner.log"
                    )
                    corner_ok = _run_ipw_subprocess(
                        workspace,
                        db_config=db_config,
                        snapshot=snapshot,
                        corner=corner,
                        rc=rc,
                        output_dir=corner_data_dir,
                        lib_paths=item["liberty_files"],
                        sdc_path=corner_sdc,
                        spef_path=spef_file,
                        log_path=log_path,
                    )
                else:
                    corner_ok = _run_ipw_once(
                        workspace,
                        ecc_module,
                        output_dir=corner_data_dir,
                        lib_paths=item["liberty_files"],
                        sdc_path=corner_sdc,
                        spef_path=spef_file,
                    )
                if not corner_ok:
                    analysis_event("power_analysis_failed", "run power analysis")
                    return _mark_incomplete(sub_flow)
                try:
                    corner_payload = _publish_corner_outputs(
                        data_dir=corner_data_dir,
                        report_root=step.report.dir,
                        feature_root=power_feature_dir,
                        corner=corner,
                        temperature=temp,
                        rc=rc,
                    )
                except (FileNotFoundError, OSError, ValueError) as error:
                    workspace.logger.error(
                        "Power analysis corner artifact publication failed for %s/%s: %s",
                        corner,
                        rc,
                        error,
                    )
                    analysis_event("power_analysis_failed", "run power analysis")
                    return _mark_incomplete(sub_flow)

            corner_entries.append(
                {
                    "corner": corner,
                    "rc": rc,
                    "temp": temp,
                    "spef_used": spef_file,
                    "power_summary": corner_payload,
                }
            )

    analysis_event("power_analysis_completed", "run power analysis")

    step_payload = {
        "schema_version": 1,
        "step": StepEnum.POWER_ANALYSIS.value,
        "corner": nominal_item["corner"],
        "rc": nominal_item["rcx_corner"],
        "temp": nominal_temp,
        "spef_used": nominal_item["spef_file"],
        "vcd_used": None,
        "power_summary": nominal_payload,
        **nominal_details,
        "corners": corner_entries,
        "worst_case": aggregate_worst_case_power(corner_entries),
    }
    try:
        write_power_step_artifact(power_feature_dir, step_payload)
    except OSError as error:
        workspace.logger.error("Power analysis step artifact publication failed: %s", error)
        return _mark_incomplete(sub_flow)

    power_summary = read_power_step_summary_json(power_step_path(power_feature_dir))
    if power_summary is None:
        workspace.logger.error("Merged power analysis step artifact is invalid")
        return False
    power_payload = sta_power_summary_payload(power_summary)
    power_metrics = StepMetrics(
        data={
            "Power internal [uW]": power_payload.get("internal_uw"),
            "Power switching [uW]": power_payload.get("switching_uw"),
            "Power dynamic [uW]": power_payload.get("dynamic_uw"),
            "Power leakage [uW]": power_payload.get("leakage_uw"),
        }
    )
    if not save_step_metrics(workspace, step, power_metrics):
        workspace.logger.error("Failed to save power QoR metrics")
        return False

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
