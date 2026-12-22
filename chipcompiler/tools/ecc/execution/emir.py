"""Run iEMIR on the routed database using iPW's per-instance power output."""

import shlex
from contextlib import ExitStack
from pathlib import Path

from chipcompiler.analysis.qor.emir import read_emir_report
from chipcompiler.data.handshake.codec import load_request
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import DesignState, StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.storage.artifacts.handshake import (
    link_requires_committed_verification,
    resolve_verified_upstream_artifact,
    resolve_verified_upstream_directory,
)
from chipcompiler.storage.artifacts.readiness import power_source
from chipcompiler.tools.ecc.emir_artifacts import (
    EMIR_REPORTER_DIRECTORY,
    discard_ir_snapshot,
    emir_feature_summary,
    publish_emir_reports,
    technology_is_synthetic,
)
from chipcompiler.tools.ecc.gds_merge import pdk_gds_files
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.utility import json_read, json_write

from ..artifact_resolvers import resolve_power_ploc
from . import scenarios
from .operations import StepOperations


def run_emir(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
) -> bool:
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

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if ecc_module is None:
        sub_flow.update_step(EccSubFlowEnum.load_data.value, StateEnum.Imcomplete)
        return False
    sub_flow.update_step(EccSubFlowEnum.load_data.value, StateEnum.Success)

    spef_path = _typical_spef_path(workspace, step)

    sub_flow.update_step(EccSubFlowEnum.run_emir.value, StateEnum.Ongoing)
    try:
        with ExitStack() as resources:
            pdn_directory, power_file = _upstream_directories(workspace, step)
            ploc_file = _resolve_ploc_for_step(
                workspace, step, pdn_directory, config.get("ploc_file_path")
            )
            gds_files, gds_layer_map = _resolve_emir_gds_inputs(workspace)
            initialized = ecc_module.init_emir(
                output_dir=step.data.steps[StepEnum.EMIR.value],
                power=power_file,
                technology_file_path=technology_file,
                ploc_file_path=ploc_file,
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
    if not ops.save_data(workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False):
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
        on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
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


def _typical_spef_path(workspace: Workspace, step: EccStep, runner=scenarios) -> str:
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
    if pdn is not None:
        ws_dir = Path(workspace.directory)
        if link_requires_committed_verification(ws_dir, pdn):
            if not pdn.attempt_id:
                raise ValueError(
                    f"{step.name} upstream PDN ({pdn.step_directory}) has no accepted attempt_id"
                )
            resolved = resolve_verified_upstream_directory(
                ws_dir,
                pdn,
                require_success=True,
            )
            if resolved is None or DesignState.PDN not in resolved[1].design_states:
                raise ValueError(
                    f"{step.name} upstream PDN ({pdn.step_directory}@{pdn.attempt_id}) "
                    "failed committed provenance verification"
                )
            pdn_directory = resolved[0]
        else:
            pdn_directory = ws_dir / pdn.step_directory
    else:
        pdn_directory = StepDirectories.of(workspace).path(StepEnum.POST_FLOORPLAN.value)
    return pdn_directory, power_file


def _resolve_ploc_for_step(
    workspace: Workspace,
    step: EccStep,
    pdn_directory: Path,
    configured_path: str | Path | None,
) -> Path:
    if configured_path:
        return Path(configured_path)
    if step.directory is not None:
        request = load_request(Path(step.directory))
        pdn = request.upstream.get(DesignState.PDN)
        ws_dir = Path(workspace.directory)
        if pdn is not None and link_requires_committed_verification(ws_dir, pdn):
            pdn_step_dir = ws_dir / pdn.step_directory
            for candidate in ("output/power.ploc", "data/fp/pdn_generator/power.ploc"):
                verified = resolve_verified_upstream_artifact(
                    ws_dir,
                    pdn,
                    pdn_step_dir / candidate,
                    require_success=True,
                )
                if verified is not None:
                    return verified
            raise ValueError(
                f"{step.name} upstream PDN ({pdn.step_directory}@{pdn.attempt_id}) "
                "is missing a manifest-verified power.ploc artifact"
            )
    return resolve_power_ploc(pdn_directory, configured_path)
