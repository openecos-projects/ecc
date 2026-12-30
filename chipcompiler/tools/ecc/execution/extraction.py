#!/usr/bin/env python
from pathlib import Path

from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.rcx_artifacts import (
    execution_rcx_config,
    wipe_stale_spef_artifacts,
)
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from chipcompiler.utility import JsonReadError

from ..artifact_reuse import can_reuse_input_bundle
from .operations import StepOperations


def run_rcx(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    copy_rcx_spef_outputs,
    resolve_rcx_dirs,
    save_rcx_spef_feature_facts,
) -> bool:
    """
    run rcx
    """
    result = False

    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        reuse_inputs = can_reuse_input_bundle(step, ecc_module)
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        # A rerun keeps the step directory, so drop previously extracted SPEFs
        # first; stale artifacts left behind by an earlier run must not be
        # mistaken for fresh extraction output.
        data_dir, _ = resolve_rcx_dirs(workspace, step)
        if data_dir is not None:
            wipe_stale_spef_artifacts(data_dir)

        try:
            config = workspace.config.get(StepEnum.RCX.value, "")
            if config and data_dir is not None:
                # EccDB's SPEF writer and all native readers support gzip.
                data_dir.mkdir(parents=True, exist_ok=True)
                config = execution_rcx_config(Path(config), data_dir, compress=True)
        except (JsonReadError, OSError) as exc:
            workspace.logger.error("Failed to prepare RCX config: %s", exc)
            sub_flow.update_step(step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete)
            return False

        try:
            if not ecc_module.init_rcx(config=config):
                workspace.logger.error("Failed to initialize RCX extraction")
                sub_flow.update_step(
                    step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete
                )
                return False
            from chipcompiler.replay.capture import anchor_native_capture

            anchor_native_capture()
            if not ecc_module.run_rcx():
                workspace.logger.error("RCX extraction failed")
                sub_flow.update_step(
                    step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete
                )
                return False
        finally:
            try:
                ecc_module.destroy_rcx()
            except Exception as exc:
                workspace.logger.error("Failed to release the RCX extractor: %s", exc)

        if not copy_rcx_spef_outputs(workspace, step):
            sub_flow.update_step(step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete)
            return False
        sub_flow.update_step(step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Success)

        if not ops.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
            reuse_inputs=reuse_inputs,
        ):
            workspace.logger.error("Failed to save RCX data")
            return finalize_save_stage(sub_flow, saved=False)
        if not save_rcx_spef_feature_facts(workspace=workspace, step=step):
            workspace.logger.error("Failed to persist RCX SPEF feature facts")
            return finalize_save_stage(sub_flow, saved=False)

        return finalize_save_stage(
            sub_flow,
            saved=True,
            on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return result
