"""Parasitic extraction stage."""

from pathlib import Path

from chipcompiler.data import (
    EccStep,
    StateEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.tools.ecc.artifact_reuse import can_reuse_input_bundle
from chipcompiler.tools.ecc.eccdb_module import EccModule
from chipcompiler.tools.ecc.metrics import (
    save_rcx_spef_feature_facts,
)
from chipcompiler.tools.ecc.rcx_artifacts import (
    copy_rcx_spef_outputs,
    execution_rcx_config,
    resolve_rcx_dirs,
    wipe_stale_spef_artifacts,
)
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.utility import JsonReadError

from . import runner


def run_rcx(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    """
    run rcx
    """
    result = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = runner.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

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

        if not runner.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
            reuse_inputs=reuse_inputs,
        ):
            sub_flow.update_step(
                step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Imcomplete
            )
            workspace.logger.error("Failed to save RCX data")
            return False
        if not save_rcx_spef_feature_facts(workspace=workspace, step=step):
            sub_flow.update_step(
                step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Imcomplete
            )
            workspace.logger.error("Failed to persist RCX SPEF feature facts")
            return False

        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

        runner.run_analysis(workspace=workspace, step=step, subflow=sub_flow)
        result = True

    return result
