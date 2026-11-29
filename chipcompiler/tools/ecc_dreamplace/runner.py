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
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.utility import json_read

from .builder import effective_config_path, write_step_config
from .checklist import DreamplaceChecklist
from .module import DreamplaceModule, DreamplaceRunMode
from .native import database_api, load_database, save_placement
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


def _placement_database(workspace, step, ecc_module, backend=None):
    database = getattr(ecc_module, "eccdb_database", ecc_module)
    if database_api(database) is not None:
        return database
    if backend == "eccdb" or (backend is None and _placement_backend(workspace, step) == "eccdb"):
        return load_database(workspace, step)
    return ecc_runner.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)


def _save_placement(workspace, step, database):
    if database_api(database) is not None:
        return save_placement(database, step)
    return ecc_runner.save_data(
        workspace=workspace, step=step, ecc_module=database, feature_step=False
    )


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
            if database_api(ecc_module) is not None:
                ecc_module.write_macro_tcl(macro_path)
                reslut = True
            else:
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
    database = getattr(ecc_module, "eccdb_database", ecc_module)
    if database_api(database) is not None:
        backend = "eccdb"
    elif backend != "eccdb" and mode in (DreamplaceRunMode.DIFF_OPT, DreamplaceRunMode.DIFF_SIZING):
        backend = "ecc"
    openroad_backend = mode is DreamplaceRunMode.PLACEMENT and backend == "openroad"
    if not openroad_backend:
        ecc_module = _placement_database(workspace, step, ecc_module, backend)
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

    if mode is DreamplaceRunMode.PLACEMENT and (
        openroad_backend
        or (
            backend == "ecc"
            and not workspace.parameters.data.get("run_analysis", True)
            and _is_final_placement(step)
        )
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
    if database_api(ecc_module) is None:
        ecc_module.feature_placement_map(json_path=step.feature.map or "")

    sub_flow.update_step(
        step_name=run_stage,
        state=StateEnum.Success,
    )

    reslut = _save_placement(workspace, step, ecc_module)

    if reslut:
        ecc_module.feature_placement_map(json_path=step.feature.map or "")

    return finalize_save_stage(
        sub_flow,
        saved=reslut,
        on_saved=(
            (lambda: run_analysis(workspace=workspace, step=step, subflow=sub_flow))
            if mode is DreamplaceRunMode.PLACEMENT
            else None
        ),
    )


def run_legalization(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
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

        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return reslut


def _prepare_inner_db_engine(
    workspace: Workspace,
    owner_step: EccStep,
    input_def: Path | None,
    input_verilog: Path | None,
    *,
    database=None,
):
    """Legalize a layout for an owning step without owning that step's subflow."""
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
    if database is not None:
        ecc_module = _placement_database(workspace, load_step, database)
    elif _placement_backend(workspace, owner_step) == "eccdb":
        ecc_module = load_database(workspace, load_step)
    else:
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
        if not keep_engine and database_api(ecc_module) is None:
            ecc_module.close()
