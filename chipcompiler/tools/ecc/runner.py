#!/usr/bin/env python
import os
from functools import partial
from pathlib import Path

from chipcompiler.data.artifacts.names import POST_SYNTHESIS_STA_CORNER
from chipcompiler.data.artifacts.names import temperature_token as temperature_token
from chipcompiler.data.pdk.profiles import require_installed_liberty
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc.checklist import EccChecklist
from chipcompiler.tools.ecc.clock_tree import (
    capture_filler_clock_tree,
    clock_tree_stage_for_step,
)
from chipcompiler.tools.ecc.drc_artifacts import save_drc_feature
from chipcompiler.tools.ecc.execution.constraints import prepare_loaded_context, step_tcl_path
from chipcompiler.tools.ecc.gds_merge import merge_pdk_cell_layouts
from chipcompiler.tools.ecc.geometry_dedup import deduplicate_step_geometry
from chipcompiler.tools.ecc.harden import export_harden_views
from chipcompiler.tools.ecc.lvs_artifacts import (
    copy_lvs_outputs,
    wipe_stale_lvs_outputs,
)
from chipcompiler.tools.ecc.metrics import (
    build_step_metrics,
    save_cts_timing_feature_facts,
    save_rcx_spef_feature_facts,
)
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.power_multicorner import (
    run_multicorner_power_analysis,
    run_power_corner_processes,
    run_synthesis_power,
)
from chipcompiler.tools.ecc.rcx_artifacts import (
    copy_rcx_spef_outputs,
    resolve_rcx_dirs,
)
from chipcompiler.tools.ecc.sta_artifacts import discard_synthesis_sta_outputs, run_sta_attempt
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.tools.ecc.utility import is_eda_exist
from chipcompiler.utility import json_read

from .execution import database, extraction, floorplan, parallel, physical, timing
from .execution.database import _existing_input_path
from .execution.floorplan import (
    apply_macro_placer_runtime_fields as apply_macro_placer_runtime_fields,
)
from .execution.operations import StepOperations
from .execution.scenarios import _parasitics_source as _parasitics_source
from .execution.scenarios import (
    _workspace_sta_config_path,
    collect_sta_signoff_items,
    typical_signoff_item,
)
from .execution.scenarios import has_parasitics as has_parasitics


class EccDesignReadError(RuntimeError):
    """Raised when ECC cannot construct a database from a design input."""


def create_db_engine(workspace: Workspace, step: WorkspaceStep) -> ECCToolsModule | None:
    """Load an ECC engine from the step input."""

    def _close_engine(ecc_module: ECCToolsModule | None) -> None:
        if ecc_module is None:
            return
        close = getattr(ecc_module, "close", None)
        if callable(close):
            close()

    def load_data() -> ECCToolsModule | None:
        ecc_module = ECCToolsModule()
        keep = False
        try:
            ecc_module.init_config(
                db_config=workspace.config.get("db") or "",
                output_dir=step.data.dir or "",
                feature_dir=step.feature.dir or "",
            )

            db_path = step.input.db or ""
            if not ecc_module.is_db_data_exists(db_path):
                return None
            try:
                loaded = ecc_module.load_data(path=db_path)
            except Exception as e:
                workspace.logger.warning(
                    f"Failed to load ECC data from {db_path}; falling back to design input: {e}"
                )
                return None

            if not loaded:
                workspace.logger.warning(
                    f"Failed to load ECC data from {db_path}; falling back to design input."
                )
                return None

            workspace.logger.info(f"Successfully loaded data from {db_path}")
            keep = True
            return ecc_module
        finally:
            if not keep:
                _close_engine(ecc_module)

    def require_design_read(input_kind: str, input_path: str, reader) -> None:
        try:
            read_ok = reader()
        except Exception as error:
            raise EccDesignReadError(
                f"ECC failed to read {input_kind} input: {input_path}"
            ) from error
        if not read_ok:
            raise EccDesignReadError(f"ECC failed to read {input_kind} input: {input_path}")

    def load_design() -> ECCToolsModule | None:
        ecc_module = ECCToolsModule()
        keep = False
        try:
            ecc_module.init_config(
                db_config=workspace.config.get("db") or "",
                output_dir=step.data.dir or "",
                feature_dir=step.feature.dir or "",
            )

            ecc_module.init_techlef(workspace.pdk.tech or "")
            ecc_module.init_lefs(workspace.pdk.lefs)

            def_path = _existing_input_path(step.input.def_)
            verilog_path = _existing_input_path(step.input.verilog)

            if step.name == StepEnum.LVS.value:
                if def_path is None:
                    return None
                require_design_read("DEF", def_path, lambda: ecc_module.read_def(def_path))
            elif def_path is not None:
                require_design_read("DEF", def_path, lambda: ecc_module.read_def(def_path))
            elif verilog_path:
                require_design_read(
                    "Verilog",
                    verilog_path,
                    lambda: ecc_module.read_verilog(
                        verilog=verilog_path, top_module=workspace.design.top_module
                    ),
                )
            else:
                return None

            keep = True
            return ecc_module
        finally:
            if not keep:
                _close_engine(ecc_module)

    def is_enable_setup() -> bool:
        if step.name == StepEnum.SYNTHESIS.value:
            return False

        return (
            _existing_input_path(step.input.def_) is not None
            or _existing_input_path(step.input.verilog) is not None
        )

    if not is_eda_exist() or not is_enable_setup():
        return None
    # Loading serialized ECC data is deliberately disabled. Always rebuild the
    # database from the current design inputs.
    return load_design()


def get_eda_instance(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> ECCToolsModule | None:
    """
    ecc_module is ecc module from db engine,
    eda instacnce may initialize data from this module if ecc_module has been set
    """
    if ecc_module is None:
        try:
            ecc_module = create_db_engine(workspace=workspace, step=step)
        except EccDesignReadError:
            raise
        except Exception as e:
            ecc_module = None
            workspace.logger.error(f"Failed to create ECC engine for step {step.name}: {e}")

    # release sta for some memory leakage issue
    if ecc_module is not None:
        ecc_module.update_step_paths(
            output_dir=step.data.dir or "",
            feature_dir=step.feature.dir or "",
        )
        prepare_loaded_context(workspace, step, ecc_module)

        from chipcompiler.replay.capture import capture_native

        capture_native(ecc_module)

    return ecc_module


def run_sta_without_spef(
    workspace: Workspace,
    step: WorkspaceStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    output_sdf: bool = True,
    max_paths: int | None = None,
    estimate_power: bool = False,
) -> bool:
    """Generate a netlist-level STA report after synthesis.

    STA is supplemental to synthesis, so callers can retain a successful
    synthesis result when this function returns ``False``.
    """
    discard_synthesis_sta_outputs(step)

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
            require_installed_liberty(missing_liberty_paths)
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
            ecc_module = ECCToolsModule()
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
        sta_config = _workspace_sta_config_path(workspace)
        if sta_config is None:
            raise ValueError("workspace STA config path is not configured")

        prepare_loaded_context(workspace, step, ecc_module)
        sdc_path = step_tcl_path(workspace, step)
        assert sdc_path is not None  # The source constraint was validated above.

        # The reporter and structured path writer have independent limits.
        run_timing = ecc_module.run_timing
        if max_paths is not None:
            run_timing = partial(run_timing, max_paths_per_analysis=max_paths)
        run_timing(
            config=sta_config,
            work_dir=work_dir,
            report_dir=report_dir,
            feature_dir=feature_dir,
            lib_paths=liberty_paths,
            sdc_path=sdc_path,
            output_sdf=output_sdf,
            max_paths=max_paths or workspace.parameters.data.get("sta_max_paths", 1000),
            corner=corner,
        )
    except Exception as exc:
        workspace.logger.warning("Post-synthesis STA failed; synthesis result is kept: %s", exc)
        return False
    if estimate_power:
        try:
            run_synthesis_power(
                workspace, ecc_module, Path(data_dir) / "pw", sdc_path, report_dir, feature_dir
            )
        except Exception as exc:
            workspace.logger.warning("Post-synthesis power estimation failed: %s", exc)
    workspace.logger.info(
        "Post-synthesis STA artifacts saved to report=%s feature=%s",
        report_dir,
        feature_dir,
    )
    return True


def _save_geometry_snapshot(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    *,
    clock_tree_graph: dict | None = None,
) -> bool:
    return database._save_geometry_snapshot(
        workspace,
        step,
        ecc_module,
        clock_tree_graph=clock_tree_graph,
        clock_tree_stage_for_step=clock_tree_stage_for_step,
        deduplicate_step_geometry=deduplicate_step_geometry,
    )


def save_data(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    *,
    feature_step: bool = True,
    clock_tree_graph: dict | None = None,
) -> bool:
    return database.save_data(
        workspace,
        step,
        ecc_module,
        feature_step=feature_step,
        clock_tree_graph=clock_tree_graph,
        _save_geometry_snapshot=_save_geometry_snapshot,
        json_read=json_read,
    )


def _operations() -> StepOperations:
    return StepOperations(EccSubFlow, get_eda_instance, save_data, run_analysis)


def run_parallel_sta(workspace, step, ecc_module, workers):
    return parallel.run_parallel_sta(
        workspace,
        step,
        ecc_module,
        workers,
        collect_sta_signoff_items=collect_sta_signoff_items,
        get_eda_instance=get_eda_instance,
        run_prepared_sta=run_prepared_sta,
    )


def run_step(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    if not is_eda_exist():
        return False

    state = False
    match step.name:
        case StepEnum.PRE_FLOORPLAN.value:
            state = run_pre_floorplan(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.MACRO_PLACEMENT.value:
            state = run_macro_placement(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.POST_FLOORPLAN.value:
            state = run_post_floorplan(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.CTS.value:
            state = run_cts(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.ROUTING.value:
            state = run_routing(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.DRC.value:
            state = run_drc(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.ANTENNA_CHECK.value:
            from .execution.antenna import run_antenna_check

            state = run_antenna_check(workspace, step, ecc_module, ops=_operations())
        case StepEnum.LVS.value:
            state = run_lvs(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.FILLER.value:
            state = run_filler(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.HARDEN.value:
            state = run_harden(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.DEFVIEW.value:
            from .execution.view import run_defview

            state = run_defview(workspace, step, ecc_module, get_eda_instance=get_eda_instance)

        case StepEnum.RCX.value:
            state = run_rcx(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.STA.value:
            from .execution.parallel import sta_workers

            workers = sta_workers(workspace, step)
            if workers > 1:
                state = run_parallel_sta(workspace, step, ecc_module, workers)
            else:
                state = run_sta(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.POWER_ANALYSIS.value:
            state = run_power_analysis(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.EMIR.value:
            from .execution.emir import run_emir

            state = run_emir(workspace, step, ecc_module, ops=_operations())

    return state


def run_analysis(workspace: Workspace, step: EccStep, subflow: EccSubFlow):
    if not workspace.parameters.data.get("run_analysis", True):
        return

    # save metrics
    build_step_metrics(workspace=workspace, step=step, subflow=subflow)

    # do checklist
    checklist = EccChecklist(workspace=workspace, workspace_step=step)
    checklist.check()


def run_cts(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    return physical.run_cts(
        workspace,
        step,
        ecc_module,
        ops=_operations(),
        _save_geometry_snapshot=_save_geometry_snapshot,
        save_cts_timing_feature_facts=save_cts_timing_feature_facts,
        step_tcl_path=step_tcl_path,
    )


def run_routing(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    return physical.run_routing(
        workspace,
        step,
        ecc_module,
        ops=_operations(),
    )


def run_drc(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    return physical.run_drc(
        workspace, step, ecc_module, ops=_operations(), save_drc_feature=save_drc_feature
    )


def run_lvs(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    return physical.run_lvs(
        workspace,
        step,
        ecc_module,
        ops=_operations(),
        copy_lvs_outputs=copy_lvs_outputs,
        wipe_stale_lvs_outputs=wipe_stale_lvs_outputs,
    )


def run_filler(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    return physical.run_filler(
        workspace,
        step,
        ecc_module,
        ops=_operations(),
        clock_tree_stage_for_step=clock_tree_stage_for_step,
        capture_filler_clock_tree=capture_filler_clock_tree,
        merge_pdk_cell_layouts=merge_pdk_cell_layouts,
    )


def run_pre_floorplan(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    return floorplan.run_pre_floorplan(
        workspace,
        step,
        ecc_module,
        ops=_operations(),
    )


def run_macro_placement(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    return floorplan.run_macro_placement(
        workspace,
        step,
        ecc_module,
        ops=_operations(),
    )


def run_post_floorplan(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    return floorplan.run_post_floorplan(
        workspace,
        step,
        ecc_module,
        ops=_operations(),
    )


def run_rcx(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    return extraction.run_rcx(
        workspace,
        step,
        ecc_module,
        ops=_operations(),
        copy_rcx_spef_outputs=copy_rcx_spef_outputs,
        resolve_rcx_dirs=resolve_rcx_dirs,
        save_rcx_spef_feature_facts=save_rcx_spef_feature_facts,
    )


def run_prepared_sta(workspace, step, ecc_module, execute_corner=None) -> bool:
    return timing.run_prepared_sta(
        workspace,
        step,
        ecc_module,
        execute_corner,
        ops=_operations(),
        collect_sta_signoff_items=collect_sta_signoff_items,
        _workspace_sta_config_path=_workspace_sta_config_path,
        generate_timing_scripts=generate_timing_scripts,
        step_tcl_path=step_tcl_path,
    )


def run_power_analysis(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Run multi-corner iPW power analysis and release its native resources."""
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)
    signoff_items = collect_sta_signoff_items(workspace, step)
    return run_multicorner_power_analysis(
        workspace,
        step,
        ecc_module,
        sub_flow=sub_flow,
        signoff_items=signoff_items,
        nominal_item=typical_signoff_item(signoff_items),
        save_data_fn=save_data,
        run_analysis_fn=run_analysis,
        run_corners_fn=run_power_corner_processes,
    )


def run_harden(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if ecc_module is None:
        return False
    sub_flow.update_step(EccSubFlowEnum.load_data.value, StateEnum.Success)

    items = collect_sta_signoff_items(workspace, step)
    if typical_signoff_item(items) is None:
        workspace.logger.error("No TYP/TYPICAL signoff STA item found for harden")
        return False
    sta_config = _workspace_sta_config_path(workspace)
    if sta_config is None:
        workspace.logger.error("Harden STA configuration is not configured")
        return False
    from chipcompiler.replay.capture import capture_native
    from chipcompiler.tools.ecc.harden_layout import save_harden_layout

    reused = export_harden_views(workspace, step, ecc_module, items, sta_config)
    if not reused and not merge_pdk_cell_layouts(workspace, step):
        return False
    sub_flow.update_step(EccSubFlowEnum.run_harden.value, StateEnum.Success)
    save_harden_layout(workspace, step, ecc_module)
    manifest = step.output.geometry_manifest
    force_full = not (manifest and manifest.is_file())
    if force_full and os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") == "1":
        # Harden exports views without changing the physical database.
        capture_native(ecc_module, force_full=True)
    capture_native(
        ecc_module, final=True, subflow=EccSubFlowEnum.run_harden.value, force_full=force_full
    )
    run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return True


def run_sta(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    def execute() -> bool:
        module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
        return module is not None and run_prepared_sta(workspace, step, module)

    return run_sta_attempt(step, execute, workspace=workspace)
