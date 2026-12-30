#!/usr/bin/env python

from dataclasses import replace
from pathlib import Path

from chipcompiler.data.types import SkippableStepEnum, StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep, StepInput
from chipcompiler.data.workspace.macro_location import (
    macro_placements,
    manual_macro_location_ready,
    manual_placement_required,
    refresh_generated_macro_location,
)
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc import EccSubFlow, EccSubFlowEnum
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, EccModule
from chipcompiler.utility import json_read

from .builder import effective_config_path, write_step_config
from .checklist import DreamplaceChecklist
from .module import DreamplaceModule, DreamplaceRunMode
from .native import database_api
from .utility import is_eda_exist


def run_analysis(workspace: Workspace, step: EccStep, subflow: EccSubFlow):
    ecc_runner.run_analysis(workspace=workspace, step=step, subflow=subflow)

    checklist = DreamplaceChecklist(workspace=workspace, workspace_step=step, init_checklist=False)
    checklist.check()


def _placement_backend(workspace: Workspace, step: EccStep) -> str:
    config_path = effective_config_path(workspace, step)
    if config_path is None:
        return "ecc"
    return str(json_read(config_path).get("place_io_engine", "ecc") or "ecc").lower()


def _placement_database(workspace, step, ecc_module):
    database = getattr(ecc_module, "eccdb_database", ecc_module)
    if database_api(ecc_module) is not None:
        ecc_module = EccDbModule(database)
        ecc_module.init_config(workspace.config.get("db") or "", step.data.dir, step.feature.dir)
    return ecc_runner.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)


def _save_placement(workspace, step, module):
    return ecc_runner.save_data(
        workspace=workspace, step=step, ecc_module=module, feature_step=False
    )


def run_step(
    workspace: Workspace,
    step: EccStep,
    ecc_module: EccModule | None = None,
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
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> bool:
    """Run macro-only placement between the two floorplan phases."""
    import logging

    logger = logging.getLogger(__name__)
    reslut = False
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = _placement_database(workspace, step, ecc_module)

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
            database = getattr(ecc_module, "eccdb_database", None)
            if database is not None:
                from chipcompiler.tools.ecc.macro_placement import apply_manual_placements

                apply_manual_placements(database, manual_placements)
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

            macro_path = workspace.config.get("macro_location", "")
            reslut = ecc_module.tcl_save(macro_path)
            if not reslut:
                sub_flow.update_step(
                    step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Imcomplete
                )
                return False

            sub_flow.update_step(
                step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Success
            )
        reslut = _save_placement(workspace, step, ecc_module)
        if reslut and manual_placements:
            refresh_generated_macro_location(workspace)
        sub_flow.update_step(
            step_name=EccSubFlowEnum.save_data.value,
            state=StateEnum.Success if reslut else StateEnum.Imcomplete,
        )
        if not reslut:
            return False

    return reslut


def run_placement(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    return _run_placement_mode(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        mode=DreamplaceRunMode.PLACEMENT,
    )


def run_diff_sizing(
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> bool:
    """Run DreamPlace standalone size-only S50 between placement and CTS."""
    return _run_placement_mode(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        mode=DreamplaceRunMode.DIFF_SIZING,
    )


def run_diff_opt(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    """Run placement-parasitic sizing/buffering/joint optimization."""
    return _run_placement_mode(workspace, step, ecc_module, DreamplaceRunMode.DIFF_OPT)


def _run_placement_mode(
    workspace: Workspace,
    step: EccStep,
    ecc_module: EccModule | None,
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
    if openroad_backend:
        from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context

        prepare_timing_context(workspace, step)
    else:
        ecc_module = _placement_database(workspace, step, ecc_module)
        if ecc_module is None:
            return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    dreamplace_module = DreamplaceModule(
        workspace=workspace,
        step=step,
        ecc_module=None if openroad_backend else ecc_module,
        input_def=step.input.def_,
        input_verilog=step.input.verilog,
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

    if openroad_backend:
        # DreamplaceModule already saved DEF and Verilog. A terminal placement
        # must finish before native feature evaluation starts routing analysis.
        from chipcompiler.replay.capture import capture_placement_result
        from chipcompiler.tools.replay import native_capture

        capture_placement_result(workspace, step, ecc_module, native_capture())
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

    assert ecc_module is not None
    analysis = workspace.parameters.data.get("run_analysis", True)
    if analysis and step.feature.map is None:
        raise ValueError("Placement map output is not configured")

    sub_flow.update_step(
        step_name=run_stage,
        state=StateEnum.Success,
    )

    reslut = _save_placement(workspace, step, ecc_module)

    sub_flow.update_step(
        step_name=EccSubFlowEnum.save_data.value,
        state=StateEnum.Success if reslut else StateEnum.Imcomplete,
    )
    if not reslut:
        return False

    # Evaluation can use scratch routing. Commit the live placement first.
    if not analysis:
        return True
    assert step.feature.map is not None
    ecc_module.feature_eval_map(step.feature.map)
    if mode is DreamplaceRunMode.PLACEMENT:
        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return reslut


def run_legalization(
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> bool:
    """
    run placement legalization
    """
    reslut = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = _placement_database(workspace, step, ecc_module)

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

        reslut = _save_placement(workspace, step, ecc_module)

        sub_flow.update_step(
            step_name=EccSubFlowEnum.save_data.value,
            state=StateEnum.Success if reslut else StateEnum.Imcomplete,
        )
        if not reslut:
            return False

        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return reslut


def _prepare_inner_db_engine(
    workspace: Workspace,
    owner_step: EccStep,
    input_def: Path | None,
    input_verilog: Path | None,
) -> EccModule | None:
    import logging

    logger = logging.getLogger(__name__)
    if not is_eda_exist():
        logger.error(
            "DreamPlace tools not available for inner legalization of %s",
            owner_step.name,
        )
        return None

    if not workspace.config.get("dreamplace"):
        from chipcompiler.data.workspace.paths import build_workspace_config_paths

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
    database=None,
) -> EccModule | None:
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

    if database is not None:
        load_step = replace(
            owner_step, input=StepInput(def_=input_def, verilog=input_verilog, db=None)
        )
        write_step_config(workspace, owner_step)
        ecc_module = _placement_database(workspace, load_step, database)
    else:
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
