#!/usr/bin/env python

from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.cts_outputs import collect_cts_outputs
from chipcompiler.tools.ecc.drc_artifacts import discard_drc_outputs
from chipcompiler.tools.ecc.gds_provenance import provenance_path, record_filler_provenance
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage, run_native_lifecycle
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum

from .database import _existing_input_path
from .operations import StepOperations


def run_cts(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    _save_geometry_snapshot,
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
        save_geometry_snapshot=lambda: _save_geometry_snapshot(
            workspace, step, ecc_module, clock_tree_graph=None
        ),
    )
    if outputs is None:
        return False

    saved = False
    try:
        if not ops.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            clock_tree_graph=outputs.clock_tree_graph,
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
    """
    run routing
    """
    result = False

    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        # Timing-driven routing is self-contained in iRT: RTInterface builds its
        # own timing engine from the shared db config (lib paths, SDC), so no
        # Python-side STA lifecycle is needed before run_routing.
        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        if (
            ecc_module.run_routing(config=workspace.config.get(f"{StepEnum.ROUTING.value}", ""))
            is False
        ):
            sub_flow.update_step(
                step_name=EccSubFlowEnum.run_routing.value, state=StateEnum.Imcomplete
            )
            return False

        sub_flow.update_step(step_name=EccSubFlowEnum.run_routing.value, state=StateEnum.Success)

        result = ops.save_data(workspace=workspace, step=step, ecc_module=ecc_module)
        return finalize_save_stage(
            sub_flow,
            saved=result,
            on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return result


def run_drc(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    save_drc_feature,
) -> bool:
    """
    run chip drc
    """
    discard_drc_outputs(step)
    result = False

    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        if not run_native_lifecycle(
            lambda: ecc_module.init_drc(
                output_dir=(step.data.steps or {}).get(StepEnum.DRC.value, "")
            ),
            ecc_module.run_drc,
            ecc_module.destroy_drc,
        ):
            sub_flow.update_step(step_name=EccSubFlowEnum.run_DRC.value, state=StateEnum.Imcomplete)
            return False

        sub_flow.update_step(step_name=EccSubFlowEnum.run_DRC.value, state=StateEnum.Success)

        result = ops.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        if not result:
            return finalize_save_stage(sub_flow, saved=False)
        if not save_drc_feature(step):
            workspace.logger.error("Failed to save DRC feature: %s", step.feature.step)
            return finalize_save_stage(sub_flow, saved=False)

        return finalize_save_stage(
            sub_flow,
            saved=True,
            on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return result


def run_lvs(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    copy_lvs_outputs,
    wipe_stale_lvs_outputs,
) -> bool:
    """
    run chip lvs
    """
    result = False

    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        verilog_path = _existing_input_path(step.input.verilog)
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
        if not run_native_lifecycle(
            lambda: ecc_module.init_lvs(
                output_dir=(step.data.steps or {}).get(StepEnum.LVS.value, "")
            ),
            ecc_module.run_lvs,
            ecc_module.destroy_lvs,
        ):
            sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Imcomplete)
            return False

        result = ops.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        if not result:
            return finalize_save_stage(sub_flow, saved=False)

        if not copy_lvs_outputs(workspace=workspace, step=step):
            sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Imcomplete)
            workspace.logger.error("LVS produced no report (ilvs.json): %s", step.feature.step)
            return finalize_save_stage(sub_flow, saved=False)

        sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Success)
        return finalize_save_stage(
            sub_flow,
            saved=True,
            on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return result


def run_filler(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    clock_tree_stage_for_step,
    capture_filler_clock_tree,
    merge_pdk_cell_layouts,
) -> bool:
    """
    run placement filler
    """
    result = False

    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        from chipcompiler.replay.capture import anchor_native_capture

        active_stage = EccSubFlowEnum.repair_antenna

        def _repair_and_run_filler() -> bool:
            nonlocal active_stage
            # Repair antennas before filler insertion so iMJ::AntennaRepairer
            # sees open row sites for diode placement; filler insertion then
            # fills the remaining sites around the inserted diodes before LVS,
            # DRC and the antenna check verify the published layout.
            from .antenna import repair_antennas

            repaired = repair_antennas(workspace, step, ecc_module)
            if not repaired:
                workspace._runtime_publication_degraded = True
            sub_flow.update_step(
                step_name=EccSubFlowEnum.repair_antenna.value,
                state=StateEnum.Success if repaired else StateEnum.Imcomplete,
            )
            active_stage = EccSubFlowEnum.run_filler
            anchor_native_capture()
            return (
                ecc_module.run_filler(config=workspace.config.get(f"{StepEnum.FILLER.value}", ""))
                is not False
            )

        try:
            completed = run_native_lifecycle(
                lambda: ecc_module.init_mj(
                    output_dir=(step.data.steps or {}).get(StepEnum.FILLER.value, "")
                ),
                _repair_and_run_filler,
                ecc_module.destroy_mj,
            )
        except Exception:
            sub_flow.update_step(step_name=active_stage.value, state=StateEnum.Imcomplete)
            raise
        if not completed:
            sub_flow.update_step(step_name=active_stage.value, state=StateEnum.Imcomplete)
            return False

        sub_flow.update_step(step_name=EccSubFlowEnum.run_filler.value, state=StateEnum.Success)

        clock_tree_graph = None
        if clock_tree_stage_for_step(workspace, step.name) == "filler":
            try:
                clock_tree_graph = capture_filler_clock_tree(workspace, step, ecc_module)
            except Exception as exc:
                workspace._runtime_publication_degraded = True
                workspace.logger.warning(
                    "filler clock-tree timing capture failed; geometry will keep topology only: %s",
                    exc,
                )

        if step.output.gds:
            provenance_path(step.output.gds).unlink(missing_ok=True)
        if ecc_module.gds_save(
            output_path=step.output.gds or "",
            layer_map_path=workspace.pdk.mapping_file or "",
        ) is False or not merge_pdk_cell_layouts(workspace, step):
            return finalize_save_stage(sub_flow, saved=False)
        result = ops.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            clock_tree_graph=clock_tree_graph,
        )
        if result:
            record_filler_provenance(workspace, step)
        return finalize_save_stage(
            sub_flow,
            saved=result,
            on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return result
