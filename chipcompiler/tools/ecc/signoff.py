"""Timing and power analysis stages."""

import os
from collections.abc import Callable
from functools import partial
from pathlib import Path

from chipcompiler.data import (
    EccStep,
    StateEnum,
    StepEnum,
    StepMetrics,
    Workspace,
    WorkspaceStep,
    workspace_config_key_path,
)
from chipcompiler.data.handshake import ParasiticsSource, load_request, parasitics_source
from chipcompiler.data.step.spef import resolve_spef
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.tools.ecc.artifact_reuse import can_reuse_input_bundle
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, EccModule
from chipcompiler.tools.ecc.metrics import (
    save_step_metrics,
)
from chipcompiler.tools.ecc.power_artifacts import (
    discard_power_artifacts,
    power_step_path,
    publish_power_report,
    publish_power_summary,
)
from chipcompiler.tools.ecc.sta_artifacts import discard_sta_outputs
from chipcompiler.tools.ecc.sta_qor import (
    POST_SYNTHESIS_STA_CORNER,
    read_power_step_summary_json,
    sta_artifact_directory,
    sta_power_summary_payload,
)
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context, step_tcl_path
from chipcompiler.utility import json_read

from . import runner


def temperature_token(temperature) -> str:
    try:
        numeric = float(temperature)
        if numeric.is_integer():
            temperature = int(numeric)
    except (TypeError, ValueError):
        pass
    return str(temperature).replace("-", "m").replace(".", "p")


def sta_config_path(workspace: Workspace) -> str | None:
    config_path = workspace_config_key_path(workspace.directory, StepEnum.STA.value)
    return os.fspath(config_path) if config_path is not None else None


def has_parasitics(workspace: Workspace, step: EccStep) -> bool:
    """Whether *step* has parasitics to read; see :func:`parasitics_source`."""
    return _parasitics_source(workspace, step) is not None


def _parasitics_source(workspace: Workspace, step: EccStep) -> ParasiticsSource | None:
    if step.directory is None:
        raise ValueError(f"{step.name} step directory is not configured")
    return parasitics_source(
        load_request(Path(step.directory)),
        declared_spef=getattr(getattr(workspace, "pdk", None), "spef", None),
    )


def collect_sta_signoff_items(workspace: Workspace, step: EccStep) -> list[dict]:
    sta_config = sta_config_path(workspace)
    if sta_config is None:
        return []
    sta_data = json_read(sta_config)
    source = _parasitics_source(workspace, step)
    if source is None:
        raise ValueError(
            f"{step.name} has no parasitics: no successful upstream RCX run, no inherited RCX "
            "outputs and no declared design.spef"
        )
    declared_spef = getattr(getattr(workspace, "pdk", None), "spef", None)

    spef_design_name = workspace.design.top_module or workspace.design.name
    items = []

    for signoff_group in sta_data.get("signoff", []):
        for corner_name, rcx_corner_names in signoff_group.items():
            for rcx_corner_name in rcx_corner_names:
                liberty = select_liberty_group(
                    sta_data.get("liberty", []), corner_name, rcx_corner_name
                )
                if liberty is None:
                    workspace.logger.error(
                        "No Liberty group for %s/%s in %s", corner_name, rcx_corner_name, sta_config
                    )
                    return []
                temperature = liberty["temperature"]
                liberty_files = liberty["path"]
                spef_name = (
                    f"{spef_design_name}_{rcx_corner_name}_{temperature_token(temperature)}C.spef"
                )
                spef_file = (
                    str(declared_spef)
                    if source.rcx_output_dir is None
                    else str(resolve_spef(source.rcx_output_dir / spef_name))
                )
                items.append(
                    {
                        "corner": corner_name,
                        "temperature": temperature,
                        "rcx_corner": rcx_corner_name,
                        "liberty_files": liberty_files,
                        "min_liberty_files": liberty.get("min_path", []),
                        "spef_file": spef_file,
                    }
                )

    return items


def typical_signoff_item(signoff_items: list[dict]) -> dict | None:
    return next(
        (
            item
            for item in signoff_items
            if item.get("corner") == "TYP" and item.get("rcx_corner") == "TYPICAL"
        ),
        None,
    )


def run_sta_without_spef(
    workspace: Workspace, step: WorkspaceStep, ecc_module: EccModule | None = None
) -> bool:
    """Generate a netlist-level STA report after synthesis.

    STA is supplemental to synthesis, so callers can retain a successful
    synthesis result when this function returns ``False``.
    """
    # A rerun keeps the step directory, so drop the previously published STA
    # artifacts first; a failed STA rerun must not leave stale reports or
    # power summaries visible as current outputs.
    for root in (step.feature.dir, step.report.dir):
        if root:
            discard_sta_outputs(Path(root) / POST_SYNTHESIS_STA_CORNER)

    try:
        netlist_path = step.output.verilog or ""
        liberty_paths = workspace.pdk.libs
        sdc_path = workspace.pdk.sdc
        data_dir = step.data.dir or ""
        report_root = step.report.dir or ""
        feature_root = step.feature.dir or ""

        if not netlist_path or not os.path.isfile(netlist_path):
            raise FileNotFoundError(f"synthesis netlist does not exist: {netlist_path}")

        missing_liberty_paths = [
            liberty_path for liberty_path in liberty_paths if not os.path.isfile(liberty_path)
        ]
        if not liberty_paths or missing_liberty_paths:
            raise FileNotFoundError(
                f"STA liberty files are missing: {missing_liberty_paths or liberty_paths}"
            )

        if not sdc_path or not os.path.isfile(sdc_path):
            raise FileNotFoundError(f"STA SDC does not exist: {sdc_path}")
        if not data_dir or not report_root or not feature_root:
            raise ValueError("synthesis STA data, report, or feature directory is not configured")

        work_dir = Path(data_dir) / "sta"
        work_dir.mkdir(parents=True, exist_ok=True)
        corner = POST_SYNTHESIS_STA_CORNER
        report_dir = Path(report_root) / corner
        feature_dir = Path(feature_root) / corner

        if ecc_module is None:
            ecc_module = EccDbModule()
            ecc_module.init_config(
                db_config=workspace.config.get("db", ""),
                output_dir=step.data.dir or "",
                feature_dir=step.feature.dir or "",
            )
        else:
            ecc_module.update_step_paths(
                output_dir=step.data.dir or "",
                feature_dir=step.feature.dir or "",
            )

        ecc_module.init_techlef(workspace.pdk.tech or "")
        ecc_module.init_lefs(workspace.pdk.lefs)
        ecc_module.read_verilog(
            verilog=netlist_path,
            top_module=workspace.design.top_module,
        )
        sta_config = sta_config_path(workspace)
        if sta_config is None:
            raise ValueError("workspace STA config path is not configured")

        prepare_timing_context(workspace, step, ecc_module)
        sdc_path = step_tcl_path(workspace, step)
        assert sdc_path is not None  # The source constraint was validated above.

        ecc_module.run_timing(
            config=sta_config,
            work_dir=work_dir,
            report_dir=report_dir,
            feature_dir=feature_dir,
            lib_paths=liberty_paths,
            sdc_path=sdc_path,
            max_paths=workspace.parameters.data.get("sta_max_paths", 1000),
            corner=corner,
        )
    except Exception as exc:
        workspace.logger.warning("Post-synthesis STA failed; synthesis result is kept: %s", exc)
        return False
    workspace.logger.info(
        "Post-synthesis STA artifacts saved to report=%s feature=%s",
        report_dir,
        feature_dir,
    )
    return True


def run_power_analysis(
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> bool:
    """Run iPW power analysis and release its native resources."""
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    ecc_module = runner.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False
    reuse_inputs = can_reuse_input_bundle(step, ecc_module)

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)
    signoff_items = collect_sta_signoff_items(workspace, step)
    if not signoff_items:
        workspace.logger.error("No signoff STA items found for power analysis")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    # iPW produces one report, so use the same TYP/TYPICAL scenario as the SDC.
    power_item = typical_signoff_item(signoff_items)
    if power_item is None:
        workspace.logger.error("No TYP/TYPICAL signoff STA item found for power analysis")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False
    liberty_files = power_item["liberty_files"]
    spef_file = power_item["spef_file"]
    if not workspace.pdk.sdc or not os.path.exists(workspace.pdk.sdc):
        workspace.logger.error("Power SDC does not exist: %s", workspace.pdk.sdc)
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False
    if not os.path.exists(spef_file):
        workspace.logger.error("Power SPEF does not exist: %s", spef_file)
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False
    missing_liberty_files = [lib_path for lib_path in liberty_files if not os.path.exists(lib_path)]
    if not liberty_files or missing_liberty_files:
        workspace.logger.error(
            "Power liberty does not exist: %s; missing: %s",
            liberty_files,
            missing_liberty_files,
        )
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    power_data_dir = (step.data.steps or {}).get(StepEnum.POWER_ANALYSIS.value, "")
    if not power_data_dir:
        workspace.logger.error("Power analysis data directory is not configured")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    power_feature_dir = step.feature.dir
    if not power_feature_dir:
        workspace.logger.error("Power analysis feature directory is not configured")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    power_report_path = step.report.step
    if power_report_path is None:
        workspace.logger.error("Power analysis report path is not configured")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    # Replay owns its spatial power evidence even when layout snapshots are disabled.
    geometry_dir = step.output.dir / "geometry" if step.output.dir else step.output.geometry
    discard_power_artifacts(power_data_dir, power_feature_dir, power_report_path, geometry_dir)

    if not ecc_module.init_pw(
        output_dir=power_data_dir,
        lib_paths=liberty_files,
        sdc_path=step_tcl_path(workspace, step) or "",
        spef_path=spef_file,
        replay_geometry_dir=(
            str(geometry_dir / "power")
            if geometry_dir and os.environ.get("ECC_REPLAY_CAPTURE_DIR")
            else ""
        ),
    ):
        workspace.logger.error("Failed to initialize power analysis")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    try:
        from chipcompiler.replay.events import analysis_event

        analysis_event("power_analysis_started", "run power analysis")
        if not ecc_module.run_pw():
            analysis_event("power_analysis_failed", "run power analysis")
            workspace.logger.error("Power analysis failed")
            sub_flow.update_step(
                step_name=EccSubFlowEnum.run_power_analysis.value,
                state=StateEnum.Imcomplete,
            )
            return False

        analysis_event("power_analysis_completed", "run power analysis")
    finally:
        ecc_module.destroy_pw()

    try:
        publish_power_report(power_data_dir, power_report_path)
        publish_power_summary(power_data_dir, power_feature_dir)
    except (FileNotFoundError, OSError, ValueError) as error:
        workspace.logger.error("Power analysis artifact publication failed: %s", error)
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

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

    if not runner.save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
        reuse_inputs=reuse_inputs,
    ):
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)
    runner.run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return True


def run_sta(
    workspace: Workspace,
    step: EccStep,
    ecc_module: EccModule | None = None,
) -> bool:
    """Run signoff STA over the configured corners."""
    from .sta_parallel import run_parallel_sta, run_timing_corner, sta_workers

    workers = sta_workers(workspace, step)
    if workers > 1:
        return run_parallel_sta(workspace, step, ecc_module, workers)
    module = runner.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if module is None:
        return False

    try:
        return run_prepared_sta(
            workspace,
            step,
            module,
            partial(run_timing_corner, module),
            reuse_inputs=can_reuse_input_bundle(step, module),
        )
    finally:
        if ecc_module is None:
            module.close()


def run_prepared_sta(
    workspace: Workspace,
    step: EccStep,
    ecc_module: EccModule | None,
    execute_corner: Callable[..., None],
    *,
    signoff_items: list[dict] | None = None,
    reuse_inputs: bool = False,
    save_outputs: Callable[[], bool] | None = None,
) -> bool:
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    if signoff_items is None:
        signoff_items = collect_sta_signoff_items(workspace, step)
    if not signoff_items:
        workspace.logger.error("No signoff STA items found")
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
        return False
    sta_config = sta_config_path(workspace)
    if sta_config is None:
        workspace.logger.error("workspace STA config path is not configured")
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
        return False

    if not workspace.pdk.sdc or not os.path.exists(workspace.pdk.sdc):
        workspace.logger.error("STA SDC does not exist: %s", workspace.pdk.sdc)
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
        return False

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
            max_paths=workspace.parameters.data.get("sta_max_paths", 1000),
            corner=corner,
        )

    workspace.logger.info("STA artifacts saved for %d corners", len(signoff_items))

    sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Success)

    if save_outputs is not None:
        result = save_outputs()
    elif ecc_module is not None:
        result = runner.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
            reuse_inputs=reuse_inputs,
        )
    else:
        return False
    sub_flow.update_step(
        step_name=EccSubFlowEnum.save_data.value,
        state=StateEnum.Success if result else StateEnum.Imcomplete,
    )
    if not result:
        return False

    runner.run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return True
