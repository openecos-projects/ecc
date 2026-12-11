#!/usr/bin/env python

from dataclasses import replace
from pathlib import Path

from chipcompiler.data import EccStep, SkippableStepEnum, StateEnum, StepEnum, StepInput, Workspace
from chipcompiler.data.handshake import load_request
from chipcompiler.data.workspace.macro_location import (
    macro_placements,
    manual_macro_location_ready,
    manual_placement_required,
)
from chipcompiler.tools.ecc import EccSubFlow, EccSubFlowEnum, ECCToolsModule
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.utility import json_read

from .builder import effective_config_path, write_step_config
from .checklist import DreamplaceChecklist
from .module import DreamplaceModule, DreamplaceRunMode
from .utility import is_eda_exist


def run_analysis(workspace: Workspace, step: EccStep, subflow: EccSubFlow):
    ecc_runner.run_analysis(workspace=workspace, step=step, subflow=subflow)

    checklist = DreamplaceChecklist(workspace=workspace, workspace_step=step, init_checklist=False)
    checklist.check()


def _placement_backend(workspace: Workspace, step: EccStep) -> str:
    config_path = effective_config_path(workspace, step)
    if config_path is None:
        return "ieda"
    return str(json_read(config_path).get("place_io_engine", "ieda") or "ieda").lower()


def _midplace_resyn_options(workspace: Workspace, step: EccStep) -> dict:
    config_path = effective_config_path(workspace, step)
    raw = json_read(config_path) if config_path is not None else {}
    return {
        "enable": bool(raw.get("midplace_resyn_enable", True)),
        "coarse_stop_overflow": float(raw.get("midplace_coarse_stop_overflow", 0.10)),
        "resyn_force": bool(raw.get("midplace_resyn_force", False)),
        "resyn_max_utilization": float(raw.get("midplace_resyn_max_utilization", 0.95)),
        "resyn_max_util_delta": float(raw.get("midplace_resyn_max_util_delta", 0.12)),
        "resyn_area_weight": float(raw.get("midplace_resyn_area_weight", 1.5)),
    }


def _is_final_placement(step: EccStep) -> bool:
    """Whether placement is the final step of the flow, as its req.json says."""
    return step.directory is not None and load_request(Path(step.directory)).final_step


def run_step(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
) -> bool:
    import logging

    logger = logging.getLogger(__name__)
    if not is_eda_exist():
        logger.error("DreamPlace tools not available for step %s", step.name)
        return False

    state = False
    match step.name:
        case StepEnum.MACRO_PLACEMENT.value:
            state = run_macro_placement(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.PLACEMENT.value:
            state = run_placement(workspace=workspace, step=step, ecc_module=ecc_module)
        case SkippableStepEnum.DIFF_OPT.value:
            state = run_diff_opt(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.DIFF_SIZING.value:
            state = run_diff_sizing(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.LEGALIZATION.value:
            state = run_legalization(workspace=workspace, step=step, ecc_module=ecc_module)

    return state


def run_macro_placement(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Run macro-only placement between the two floorplan phases."""
    import logging

    logger = logging.getLogger(__name__)
    reslut = False
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = ecc_runner.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        manual_placements = macro_placements(workspace)
        if manual_placement_required(workspace) and not manual_macro_location_ready(workspace):
            workspace.logger.error(
                "Manual macro placement is required, but macro.placements and %s are not "
                "configured. Complete macro placement in Chip Viewer or run `ecc macro`, "
                "then rerun macro_placement.",
                workspace.config.get("macro_location", "config/macro_location.tcl"),
            )
            sub_flow.update_step(
                step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Imcomplete
            )
            return False
        if manual_placements:
            logger.info(
                "macro.placements set (%d entries); skipping DreamPlace, using %s",
                len(manual_placements),
                workspace.config.get("macro_location", ""),
            )
            sub_flow.update_step(
                step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Success
            )
        else:
            dreamplace_module = DreamplaceModule(
                workspace=workspace,
                step=step,
                ecc_module=ecc_module,
                input_def=step.input.def_,
                input_verilog=step.input.verilog,
                output_def=step.output.def_,
                output_verilog=step.output.verilog,
            )
            reslut = dreamplace_module.run_macro_placement()
            if not reslut:
                sub_flow.update_step(
                    step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Imcomplete
                )
                return False

            reslut = ecc_module.tcl_save(workspace.config.get("macro_location", ""))
            if not reslut:
                sub_flow.update_step(
                    step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Imcomplete
                )
                return False

            sub_flow.update_step(
                step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Success
            )
        reslut = ecc_runner.save_data(
            workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False
        )
        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

    return reslut


def run_placement(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    return _run_placement_mode(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        mode=DreamplaceRunMode.PLACEMENT,
    )


def run_diff_sizing(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Run DreamPlace standalone size-only S50 between placement and CTS."""
    return _run_placement_mode(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        mode=DreamplaceRunMode.DIFF_SIZING,
    )


def run_diff_opt(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Run placement-parasitic sizing/buffering/joint optimization."""
    return _run_placement_mode(workspace, step, ecc_module, DreamplaceRunMode.DIFF_OPT)


def _run_placement_mode(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None,
    mode: DreamplaceRunMode,
) -> bool:
    reslut = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    run_stage = {
        DreamplaceRunMode.PLACEMENT: EccSubFlowEnum.run_placement.value,
        DreamplaceRunMode.DIFF_OPT: EccSubFlowEnum.run_diff_opt.value,
        DreamplaceRunMode.DIFF_SIZING: EccSubFlowEnum.run_diff_sizing.value,
    }[mode]
    backend = _placement_backend(workspace, step)
    if mode in (
        DreamplaceRunMode.DIFF_OPT,
        DreamplaceRunMode.DIFF_SIZING,
    ):
        backend = "ecc"
    openroad_backend = mode is DreamplaceRunMode.PLACEMENT and backend == "openroad"
    if not openroad_backend:
        ecc_module = ecc_runner.get_eda_instance(
            workspace=workspace, step=step, ecc_module=ecc_module
        )
        if ecc_module is None:
            return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    placement_input_def = step.input.def_
    placement_input_verilog = step.input.verilog
    if mode is DreamplaceRunMode.PLACEMENT and backend == "ecc":
        midplace_opts = _midplace_resyn_options(workspace, step)
        if midplace_opts["enable"]:
            from chipcompiler.tools.ecc_sizer.runner import run_midplace_sizer

            workdir = step.data.workdir_for(step.name)
            if workdir is None:
                sub_flow.update_step(step_name=run_stage, state=StateEnum.Imcomplete)
                return False
            midplace_dir = Path(workdir) / "midplace"
            midplace_dir.mkdir(parents=True, exist_ok=True)
            coarse_def = midplace_dir / "01_coarse_gp.def"
            coarse_v = midplace_dir / "01_coarse_gp.v"
            midplace_def = midplace_dir / "02_midplace.def"
            midplace_v = midplace_dir / "02_midplace.v"

            coarse_module = DreamplaceModule(
                workspace=workspace,
                step=step,
                ecc_module=ecc_module,
                input_def=step.input.def_,
                input_verilog=step.input.verilog,
                output_def=coarse_def,
                output_verilog=coarse_v,
            )
            if not coarse_module.run_coarse_gp(stop_overflow=midplace_opts["coarse_stop_overflow"]):
                sub_flow.update_step(step_name=run_stage, state=StateEnum.Imcomplete)
                return False

            if not run_midplace_sizer(
                workspace,
                step,
                workdir=midplace_dir,
                input_def=coarse_def,
                input_verilog=coarse_v,
                output_def=midplace_def,
                output_verilog=midplace_v,
                resyn_enable=True,
                resyn_force=midplace_opts["resyn_force"],
                resyn_max_util=midplace_opts["resyn_max_utilization"],
                resyn_max_util_delta=midplace_opts["resyn_max_util_delta"],
                resyn_area_weight=midplace_opts["resyn_area_weight"],
            ):
                sub_flow.update_step(step_name=run_stage, state=StateEnum.Imcomplete)
                return False

            if ecc_module is None:
                return False
            ecc_module.close()
            midplace_load_step = replace(
                step,
                input=StepInput(def_=midplace_def, verilog=midplace_v, db=None),
            )
            ecc_module = ecc_runner.create_db_engine(workspace, midplace_load_step)
            if ecc_module is None:
                sub_flow.update_step(step_name=run_stage, state=StateEnum.Imcomplete)
                return False
            placement_input_def = midplace_def
            placement_input_verilog = midplace_v

    dreamplace_module = DreamplaceModule(
        workspace=workspace,
        step=step,
        ecc_module=None if openroad_backend else ecc_module,
        input_def=placement_input_def,
        input_verilog=placement_input_verilog,
        output_def=step.output.def_,
        output_verilog=step.output.verilog,
    )
    if mode is DreamplaceRunMode.DIFF_OPT:
        reslut = dreamplace_module.run_diff_opt()
    elif mode is DreamplaceRunMode.DIFF_SIZING:
        reslut = dreamplace_module.run_diff_sizing()
    else:
        reslut = dreamplace_module.run_placement()
    if not reslut:
        sub_flow.update_step(
            step_name=run_stage,
            state=StateEnum.Imcomplete,
        )
        return False

    ws_params = getattr(workspace, "parameters", None)
    run_analysis_enabled = (getattr(ws_params, "data", None) or {}).get("run_analysis", True)
    if mode is DreamplaceRunMode.PLACEMENT and (
        openroad_backend
        or (backend == "ecc" and not run_analysis_enabled and _is_final_placement(step))
    ):
        # DreamplaceModule already saved DEF and Verilog for placement-only output.
        from chipcompiler.replay.capture import capture_placement_result

        capture_placement_result(workspace, step, ecc_module)
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_placement.value,
            state=StateEnum.Success,
            info={
                "backend": backend,
                "placement_only": True,
                "downstream_steps_skipped": ["save data", "analysis"],
            },
        )
        return True

    if backend == "ecc":
        if ecc_module is None:
            return False
        # The placement provider owns its mutated DB. Re-read its committed
        # outputs before feature/save_data so the input DB cannot overwrite them.
        ecc_module.close()
        load_step = replace(
            step,
            input=StepInput(def_=step.output.def_, verilog=step.output.verilog, db=None),
        )
        ecc_module = ecc_runner.create_db_engine(workspace, load_step)
        if ecc_module is None:
            sub_flow.update_step(
                step_name=run_stage,
                state=StateEnum.Imcomplete,
            )
            return False

    if ecc_module is None:
        return False

    sub_flow.update_step(
        step_name=run_stage,
        state=StateEnum.Success,
    )

    # Persist committed DEF/Verilog/DB artifacts before feature_placement_map:
    # native placement-map evaluation runs EarlyRouter (runERT), which clears
    # existing + ROUTED regular-net wire lists on the in-memory IdbDesign.
    reslut = ecc_runner.save_data(
        workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False
    )

    if reslut:
        ecc_module.feature_placement_map(json_path=step.feature.map or "")

    sub_flow.update_step(
        step_name=EccSubFlowEnum.save_data.value,
        state=StateEnum.Success if reslut else StateEnum.Imcomplete,
    )
    if not reslut:
        return False

    if mode is DreamplaceRunMode.PLACEMENT:
        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return reslut


def run_legalization(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """
    run placement legalization
    """
    reslut = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = ecc_runner.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        # run ecc dreamplace
        dreamplace_module = DreamplaceModule(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            input_def=step.input.def_,
            input_verilog=step.input.verilog,
            output_def=step.output.def_,
            output_verilog=step.output.verilog,
        )
        reslut = dreamplace_module.run_legalization()
        if not reslut:
            sub_flow.update_step(
                step_name=EccSubFlowEnum.run_legalization.value, state=StateEnum.Imcomplete
            )
            return False

        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_legalization.value, state=StateEnum.Success
        )

        reslut = ecc_runner.save_data(
            workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False
        )

        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return reslut


def _prepare_inner_db_engine(
    workspace: Workspace,
    owner_step: EccStep,
    input_def: Path | None,
    input_verilog: Path | None,
) -> ECCToolsModule | None:
    import logging

    logger = logging.getLogger(__name__)
    if not is_eda_exist():
        logger.error(
            "DreamPlace tools not available for inner legalization of %s",
            owner_step.name,
        )
        return None

    if not workspace.config.get("dreamplace"):
        from chipcompiler.data import build_workspace_config_paths

        workspace.config["dreamplace"] = build_workspace_config_paths(workspace)["dreamplace"]
    if not Path(workspace.config["dreamplace"]).is_file():
        logger.error(
            "DreamPlace config is missing for inner legalization of %s",
            owner_step.name,
        )
        return None
    # The owner resolves its own DreamPlace config into its step directory.
    write_step_config(workspace, owner_step)

    load_step = replace(
        owner_step,
        input=StepInput(def_=input_def, verilog=input_verilog, db=None),
    )
    ecc_module = ecc_runner.create_db_engine(workspace, load_step)
    if ecc_module is None:
        logger.error(
            "Failed to rebuild ECC database for inner legalization of %s",
            owner_step.name,
        )
        return None
    return ecc_module


def refine_layout_timing_dp(
    workspace: Workspace,
    owner_step: EccStep,
    input_def: Path | None,
    input_verilog: Path | None,
    *,
    output_def: Path,
) -> bool:
    """Legalize and run timing-driven detailed placement into *output_def*."""
    import logging

    logger = logging.getLogger(__name__)
    ecc_module = _prepare_inner_db_engine(workspace, owner_step, input_def, input_verilog)
    if ecc_module is None:
        return False

    output_path = Path(output_def)
    output_path.unlink(missing_ok=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        dreamplace_module = DreamplaceModule(
            workspace=workspace,
            step=owner_step,
            ecc_module=ecc_module,
            input_def=input_def,
            input_verilog=input_verilog,
            output_def=output_path,
            output_verilog=None,
        )
        if not dreamplace_module.run_timing_driven_dp() or not output_path.is_file():
            logger.error("DreamPlace timing-driven DP failed for %s", owner_step.name)
            output_path.unlink(missing_ok=True)
            return False
        return True
    finally:
        ecc_module.close()


def legalize_layout(
    workspace: Workspace,
    owner_step: EccStep,
    input_def: Path | None,
    input_verilog: Path | None,
    *,
    timing_driven_dp: bool = False,
) -> ECCToolsModule | None:
    """Legalize a layout for an owning step without owning that step's subflow."""
    import logging

    logger = logging.getLogger(__name__)
    if timing_driven_dp:
        workdir = owner_step.data.workdir_for(owner_step.name)
        if workdir is None:
            logger.error("Missing workdir for inner timing-driven DP of %s", owner_step.name)
            return None
        tdp_def = Path(workdir) / "dreamplace_timing_dp.def.gz"
        try:
            if not refine_layout_timing_dp(
                workspace,
                owner_step,
                input_def,
                input_verilog,
                output_def=tdp_def,
            ):
                return None
            load_step = replace(
                owner_step,
                input=StepInput(def_=tdp_def, verilog=input_verilog, db=None),
            )
            ecc_module = ecc_runner.create_db_engine(workspace, load_step)
            if ecc_module is None:
                logger.error(
                    "Failed to reload ECC database after timing-driven DP of %s",
                    owner_step.name,
                )
            return ecc_module
        finally:
            tdp_def.unlink(missing_ok=True)

    ecc_module = _prepare_inner_db_engine(workspace, owner_step, input_def, input_verilog)
    if ecc_module is None:
        return None

    keep_engine = False
    try:
        dreamplace_module = DreamplaceModule(
            workspace=workspace,
            step=owner_step,
            ecc_module=ecc_module,
            input_def=input_def,
            input_verilog=input_verilog,
            output_def=None,
            output_verilog=None,
        )
        if not dreamplace_module.run_legalization():
            logger.error("DreamPlace legalization failed for %s", owner_step.name)
            return None
        keep_engine = True
        return ecc_module
    finally:
        if not keep_engine:
            ecc_module.close()
