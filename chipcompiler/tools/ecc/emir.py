"""Run iEMIR on the routed database using iPW's per-instance power output."""

import shlex
from contextlib import ExitStack
from pathlib import Path

from chipcompiler.analysis.qor.emir import read_emir_report
from chipcompiler.data import EccStep, StateEnum, StepEnum, Workspace
from chipcompiler.data.handshake import load_request, power_source
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import DesignState
from chipcompiler.tools.ecc.emir_artifacts import (
    EMIR_REPORTER_DIRECTORY,
    discard_ir_snapshot,
    emir_feature_summary,
    publish_emir_reports,
)
from chipcompiler.tools.ecc.gds_merge import pdk_gds_files
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.utility import json_read, json_write

from .artifact_resolvers import resolve_power_ploc

#: The packaged placeholder technology file the workspace injects when none is
#: configured (see data.workspace._refresh_emir_config). IR/EM numbers computed
#: with it verify execution and data handoff only: they are not foundry data.
SYNTHETIC_TECHNOLOGY_NAME = "ics55_synthetic.tech"


def technology_is_synthetic(technology_file: str | Path | None) -> bool:
    """Whether *technology_file* is the packaged placeholder, not foundry data."""
    return bool(technology_file) and Path(technology_file).name == SYNTHETIC_TECHNOLOGY_NAME


def run_emir(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    # Share the runner's database/artifact lifecycle without eagerly importing
    # the dispatcher back into this step module.
    from chipcompiler.tools.ecc import runner

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    discard_ir_snapshot(step.data.steps[StepEnum.EMIR.value])
    config = json_read(workspace.config[StepEnum.EMIR.value])
    allow_unmapped = config.get("allow_unmapped_pg_pins", False)
    if allow_unmapped:
        workspace.logger.warning(
            "Exploratory EMIR: unmapped PG pins are allowed. See supply_coverage.rpt for "
            "omitted currents; successful execution is not full-chip EMIR signoff."
        )
    workspace_arg = shlex.quote(str(workspace.directory.resolve()))
    set_tech_cmd = f"ecc param set emir.technology_file_path <path> --workspace {workspace_arg}"
    technology_file = config["technology_file_path"]
    if not technology_file:
        workspace.logger.error(
            "EMIR technology file is unset. Run `%s` "
            "or set the file in ECOS Studio under Edit -> Config -> EMIR.",
            set_tech_cmd,
        )
        sub_flow.update_step(EccSubFlowEnum.run_emir.value, StateEnum.Imcomplete)
        return False
    synthetic = technology_is_synthetic(technology_file)
    if synthetic:
        workspace.logger.warning(
            "EMIR is using synthetic test data (ics55_synthetic.tech) at %s; its IR/EM "
            "numbers verify execution and data handoff only and cannot support foundry "
            "signoff. Configure a real technology file with `%s`.",
            technology_file,
            set_tech_cmd,
        )

    ecc_module = runner.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if ecc_module is None:
        sub_flow.update_step(EccSubFlowEnum.load_data.value, StateEnum.Imcomplete)
        return False
    sub_flow.update_step(EccSubFlowEnum.load_data.value, StateEnum.Success)

    spef_path = _typical_spef_path(workspace, step, runner)

    sub_flow.update_step(EccSubFlowEnum.run_emir.value, StateEnum.Ongoing)
    try:
        with ExitStack() as resources:
            pdn_directory, power_file = _upstream_directories(workspace, step)
            gds_files, gds_layer_map = _resolve_emir_gds_inputs(workspace)
            initialized = ecc_module.init_emir(
                output_dir=step.data.steps[StepEnum.EMIR.value],
                power=power_file,
                technology_file_path=technology_file,
                ploc_file_path=resolve_power_ploc(pdn_directory, config.get("ploc_file_path")),
                spef_path=spef_path,
                supply_ground_nets=config.get("supply_ground_nets", {}),
                gds_files=gds_files,
                gds_layer_map=gds_layer_map,
                allow_unmapped_pg_pins=allow_unmapped,
            )
            if not initialized:
                workspace.logger.error("Failed to initialize EMIR")
                sub_flow.update_step(EccSubFlowEnum.run_emir.value, StateEnum.Imcomplete)
                return False
            resources.callback(ecc_module.destroy_emir)
            if not ecc_module.run_emir():
                workspace.logger.error("EMIR analysis failed")
                sub_flow.update_step(EccSubFlowEnum.run_emir.value, StateEnum.Imcomplete)
                return False
    except Exception:
        sub_flow.update_step(EccSubFlowEnum.run_emir.value, StateEnum.Imcomplete)
        raise

    sub_flow.update_step(EccSubFlowEnum.run_emir.value, StateEnum.Success)
    if not runner.save_data(
        workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False
    ):
        sub_flow.update_step(EccSubFlowEnum.save_data.value, StateEnum.Imcomplete)
        return False
    native = step.data.steps[StepEnum.EMIR.value] / EMIR_REPORTER_DIRECTORY
    report_dir = step.report.dir
    if report_dir is None:
        workspace._runtime_publication_degraded = True
        workspace.logger.warning("EMIR report directory is not configured")
    else:
        try:
            publish_emir_reports(
                data_dir=step.data.steps[StepEnum.EMIR.value],
                report_dir=report_dir,
            )
        except Exception as error:
            workspace._runtime_publication_degraded = True
            report_dir = None
            workspace.logger.warning("Failed to publish EMIR reports: %s", error)
    facts = read_emir_report(workspace.directory, report_dir or native)
    measurements = {
        "emir_ir_drop_ratio": facts.max_ir_drop_pct,
        "emir_em_violation_count": facts.em_violations if facts.em_evaluated else None,
    }
    details = emir_feature_summary(
        report_dir or native,
        technology_is_synthetic=synthetic,
        allow_unmapped_pg_pins=allow_unmapped,
    )
    from chipcompiler.tools.ecc.metrics import build_metrics_emir

    saved = (
        step.feature.step is not None
        and json_write(step.feature.step, {"emir": {**measurements, **details}})
        and build_metrics_emir(workspace, step) is not None
    )
    return finalize_save_stage(
        sub_flow,
        saved=saved,
        on_saved=lambda: runner.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
    )


def _resolve_emir_gds_inputs(workspace: Workspace) -> tuple[list[Path], Path | None]:
    """Return a valid (gds_files, layer_map) pair for iEMIR, or ([], None)."""
    gds_files = pdk_gds_files(workspace.pdk)
    gds_layer_map = workspace.pdk.mapping_file
    if gds_files and not gds_layer_map:
        workspace.logger.warning(
            "PDK GDS libraries are available (%d file(s)), but pdk.mapping_file is unset; "
            "skipping runtime GDS IO-master extraction. Set pdk.overrides.mapping_file "
            "to enable GDS-backed IO-ring EMIR.",
            len(gds_files),
        )
        return [], None
    if not gds_files:
        return [], None
    return gds_files, gds_layer_map


def _typical_spef_path(workspace: Workspace, step: EccStep, runner) -> str:
    """The typical corner's SPEF, or "" when the step has no parasitics."""
    if not runner.has_parasitics(workspace, step):
        return ""
    item = runner.typical_signoff_item(runner.collect_sta_signoff_items(workspace, step))
    return item["spef_file"] if item is not None else ""


def _upstream_directories(workspace: Workspace, step: EccStep) -> tuple[Path, Path]:
    """The steps that built the power grid and analyzed power, from req.json.

    A grid the project declares instead of building has no upstream step; it
    is read from the post_floorplan directory the ledger records. Power comes
    as :func:`power_source` resolves it, including an inherited power analysis.
    """
    if step.directory is None:
        raise ValueError(f"{step.name} step directory is not configured")
    request = load_request(Path(step.directory))
    power_file = power_source(request)
    if power_file is None:
        raise ValueError(
            f"{step.name} has no power analysis: no successful upstream power_analysis "
            "run and no inherited power outputs"
        )
    pdn = request.upstream.get(DesignState.PDN)
    pdn_directory = (
        Path(workspace.directory) / pdn.step_directory
        if pdn is not None
        else StepDirectories.of(workspace).path(StepEnum.POST_FLOORPLAN.value)
    )
    return pdn_directory, power_file
