#!/usr/bin/env python

from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.cts_outputs import collect_cts_outputs
from chipcompiler.tools.ecc.drc_artifacts import discard_drc_outputs
from chipcompiler.tools.ecc.gds_provenance import provenance_path, record_filler_provenance
from chipcompiler.tools.ecc.lifecycle import (
    finalize_save_stage,
    record_native_failure,
    run_native_lifecycle,
)
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum

from ..artifact_reuse import can_reuse_input_bundle, existing_input_path
from ..clock_tree import ClockTreeCaptureError, clock_tree_stage_for_step
from ..drc_artifacts import populate_drc_pack
from ..gds_merge import GdsSaveError, export_step_gds, gds_merge_metadata_path
from ..snapshot import save_eccdb_snapshot
from .antenna import repair_antennas
from .operations import StepOperations


def run_cts(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    save_cts_timing_feature_facts,
    step_tcl_path,
) -> bool:
    """Run CTS and persist its design and timing artifacts."""
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)
    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if ecc_module is None:
        return False
    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    executed = False
    try:
        try:
            configured = ecc_module.update_sta_data_config(
                db_config=workspace.config.get("db", ""),
                output_dir=step.data.dir or "",
                lib_paths=[*workspace.pdk.libs],
                sdc_path=step_tcl_path(workspace, step) or "",
            )
        except Exception as exc:
            workspace.logger.error("Failed to configure CTS timing data: %s", exc)
            raise
        if configured is False:
            workspace.logger.error("Failed to configure CTS timing data")
            return False
        from chipcompiler.replay.capture import anchor_native_capture

        cts_output = (step.data.steps or {}).get(StepEnum.CTS.value, "")
        anchor_native_capture()
        run_ok = ecc_module.run_cts(
            config=workspace.config.get(StepEnum.CTS.value, ""),
            output=cts_output,
            step_json=step.feature.step,
            capture_clock_tree=clock_tree_stage_for_step(workspace, step.name) == "cts",
        )

        executed = True
    finally:
        if not executed:
            sub_flow.update_step(step_name=EccSubFlowEnum.run_CTS.value, state=StateEnum.Imcomplete)
    outputs = collect_cts_outputs(
        workspace,
        step,
        ecc_module,
        sub_flow,
        cts_output,
        run_ok=run_ok,
        save_geometry_snapshot=lambda: save_eccdb_snapshot(workspace, step, ecc_module),
    )
    if outputs is None:
        return False

    saved = False
    try:
        if not ops.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
        ):
            return False
        if outputs.timing_quality is not None and not save_cts_timing_feature_facts(
            step, outputs.timing_quality
        ):
            workspace.logger.error("Failed to persist CTS timing feature facts")
            return False
        saved = True
    finally:
        sub_flow.update_step(
            step_name=EccSubFlowEnum.save_data.value,
            state=StateEnum.Success if saved else StateEnum.Imcomplete,
        )

    ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return True


def run_routing(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
) -> bool:
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    # Timing-driven routing is self-contained in iRT: RTInterface builds its
    # own timing engine from the shared db config (lib paths, SDC), so no
    # Python-side STA lifecycle is needed before run_routing.
    from chipcompiler.replay.capture import anchor_native_capture

    anchor_native_capture()
    with record_native_failure(sub_flow, EccSubFlowEnum.run_routing):
        ok = ecc_module.run_routing(
            config=workspace.config.get(StepEnum.ROUTING.value, ""),
            step_json=step.feature.step,
        )
    if ok is False:
        sub_flow.update_step(EccSubFlowEnum.run_routing.value, StateEnum.Imcomplete)
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.run_routing.value, state=StateEnum.Success)

    result = ops.save_data(workspace=workspace, step=step, ecc_module=ecc_module)
    sub_flow.update_step(
        step_name=EccSubFlowEnum.save_data.value,
        state=StateEnum.Success if result else StateEnum.Imcomplete,
    )
    if not result:
        return False

    ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return result


def run_drc(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    save_drc_feature,
) -> bool:
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False
    reuse_inputs = can_reuse_input_bundle(step, ecc_module)

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    from chipcompiler.replay.capture import anchor_native_capture

    anchor_native_capture()
    discard_drc_outputs(step)
    data_dir = (step.data.steps or {}).get(StepEnum.DRC.value)
    if not data_dir:
        workspace.logger.error("DRC data directory is not configured")
        return False
    with record_native_failure(sub_flow, EccSubFlowEnum.run_DRC):
        ok = run_native_lifecycle(
            lambda: ecc_module.init_drc(output_dir=data_dir),
            ecc_module.run_drc,
            ecc_module.destroy_drc,
        )
    if ok is False:
        sub_flow.update_step(EccSubFlowEnum.run_DRC.value, StateEnum.Imcomplete)
        return False
    violations = populate_drc_pack(step, ecc_module)
    if violations is None:
        sub_flow.update_step(EccSubFlowEnum.run_DRC.value, StateEnum.Imcomplete)
        workspace.logger.error("Failed to embed DRC violations in the snapshot")
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.run_DRC.value, state=StateEnum.Success)

    result = ops.save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
        reuse_inputs=reuse_inputs,
    )
    if result and not save_drc_feature(step, violations=violations):
        workspace.logger.error("Failed to save DRC feature: %s", step.feature.step)
        result = False
    return finalize_save_stage(
        sub_flow,
        saved=result,
        on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
    )


def run_lvs(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    copy_lvs_outputs,
    wipe_stale_lvs_outputs,
) -> bool:
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False
    reuse_inputs = can_reuse_input_bundle(step, ecc_module)

    verilog_path = existing_input_path(step.input.verilog)
    if verilog_path is None:
        workspace.logger.error("LVS netlist input does not exist: %s", step.input.verilog)
        return False
    if not ecc_module.read_lvs_verilog(verilog_path, workspace.design.top_module):
        workspace.logger.error("Failed to load LVS netlist: %s", verilog_path)
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    wipe_stale_lvs_outputs(step)
    from chipcompiler.replay.capture import anchor_native_capture

    anchor_native_capture()
    with record_native_failure(sub_flow, EccSubFlowEnum.run_LVS):
        ok = run_native_lifecycle(
            lambda: ecc_module.init_lvs(
                output_dir=(step.data.steps or {}).get(StepEnum.LVS.value, "")
            ),
            ecc_module.run_lvs,
            ecc_module.destroy_lvs,
        )
    if ok is False:
        sub_flow.update_step(EccSubFlowEnum.run_LVS.value, StateEnum.Imcomplete)
        return False

    result = ops.save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
        reuse_inputs=reuse_inputs,
    )
    if not result:
        return finalize_save_stage(sub_flow, saved=False)

    if not copy_lvs_outputs(workspace=workspace, step=step):
        sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Imcomplete)
        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Imcomplete)
        workspace.logger.error("LVS produced no report (ilvs.json): %s", step.feature.step)
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Success)
    sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

    ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return result


def run_filler(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    clock_tree_stage_for_step,
    capture_filler_clock_tree,
) -> bool:
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    from chipcompiler.replay.capture import anchor_native_capture

    with record_native_failure(sub_flow, EccSubFlowEnum.run_filler):
        ecc_module.init_mj(output_dir=(step.data.steps or {}).get(StepEnum.FILLER.value, ""))
        try:
            anchor_native_capture()
            # Repair needs vacant sites. Both operations must use the same
            # database before any layout, netlist or GDS is published.
            repaired = repair_antennas(workspace, step, ecc_module)
            if not repaired:
                workspace._runtime_publication_degraded = True
            sub_flow.update_step(
                step_name=EccSubFlowEnum.repair_antenna.value,
                state=StateEnum.Success if repaired else StateEnum.Imcomplete,
            )
            ok = ecc_module.run_filler(config=workspace.config.get(StepEnum.FILLER.value, ""))
        finally:
            ecc_module.destroy_mj()
    if ok is False:
        sub_flow.update_step(EccSubFlowEnum.run_filler.value, StateEnum.Imcomplete)
        return False

    with record_native_failure(sub_flow, EccSubFlowEnum.run_filler):
        if step.output.gds:
            provenance_path(step.output.gds).unlink(missing_ok=True)
            gds_merge_metadata_path(step.output.gds).unlink(missing_ok=True)
        try:
            export_step_gds(workspace, step, ecc_module)
        except GdsSaveError as exc:
            workspace.logger.error("%s", exc)
            sub_flow.update_step(
                step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Imcomplete
            )
            return False
    sub_flow.update_step(step_name=EccSubFlowEnum.run_filler.value, state=StateEnum.Success)
    if clock_tree_stage_for_step(workspace, step.name) == "filler":
        try:
            capture_filler_clock_tree(workspace, step, ecc_module)
        except ClockTreeCaptureError as exc:
            workspace._runtime_publication_degraded = True
            ecc_module.clear_clock_tree()
            workspace.logger.warning("Filler clock tree was not captured: %s", exc)
    result = ops.save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
    )
    sub_flow.update_step(
        step_name=EccSubFlowEnum.save_data.value,
        state=StateEnum.Success if result else StateEnum.Imcomplete,
    )
    if not result:
        return False

    record_filler_provenance(workspace, step)
    ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return result
