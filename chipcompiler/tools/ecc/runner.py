#!/usr/bin/env python
import os
from pathlib import Path

from chipcompiler.data import (
    EccStep,
    StateEnum,
    StepEnum,
    Workspace,
    WorkspaceStep,
)
from chipcompiler.tools.ecc.checklist import EccChecklist
from chipcompiler.tools.ecc.clock_tree import (
    ClockTreeCaptureError,
    capture_filler_clock_tree,
    clock_tree_stage_for_step,
)
from chipcompiler.tools.ecc.drc_artifacts import populate_drc_pack, save_drc_feature
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, EccModule
from chipcompiler.tools.ecc.gds_merge import merge_pdk_cell_layouts
from chipcompiler.tools.ecc.harden import export_harden_views
from chipcompiler.tools.ecc.lvs_artifacts import (
    copy_lvs_outputs as copy_lvs_outputs,
)
from chipcompiler.tools.ecc.lvs_artifacts import (
    wipe_stale_lvs_outputs,
)
from chipcompiler.tools.ecc.metrics import (
    build_step_metrics,
    save_cts_timing_feature_facts,
)
from chipcompiler.tools.ecc.rcx import run_rcx
from chipcompiler.tools.ecc.signoff import (
    collect_sta_signoff_items as collect_sta_signoff_items,
)
from chipcompiler.tools.ecc.signoff import (
    has_parasitics as has_parasitics,
)
from chipcompiler.tools.ecc.signoff import (
    run_power_analysis,
    run_sta,
    sta_config_path,
)
from chipcompiler.tools.ecc.signoff import (
    run_sta_without_spef as run_sta_without_spef,
)
from chipcompiler.tools.ecc.signoff import (
    typical_signoff_item as typical_signoff_item,
)
from chipcompiler.tools.ecc.snapshot import publish_snapshot
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context, step_tcl_path
from chipcompiler.tools.ecc.utility import is_eda_exist
from chipcompiler.utility import json_read, json_write

ECCToolsPlot: type | None = None


class EccDesignReadError(RuntimeError):
    """Raised when ECC cannot construct a database from a design input."""


def _existing_input_path(path: Path | None) -> str | None:
    if not path:
        return None

    path_text = os.fspath(path)
    gzip_path = path_text if path_text.endswith(".gz") else f"{path_text}.gz"
    plain_path = path_text[:-3] if path_text.endswith(".gz") else path_text

    if os.path.exists(gzip_path):
        return gzip_path
    if os.path.exists(plain_path):
        return plain_path

    return None


def create_db_engine(workspace: Workspace, step: WorkspaceStep) -> EccModule | None:
    """Load an ECC engine from the step input."""

    def _close_engine(ecc_module: EccModule | None) -> None:
        if ecc_module is None:
            return
        close = getattr(ecc_module, "close", None)
        if callable(close):
            close()

    def require_design_read(input_kind: str, input_path: str, reader) -> None:
        try:
            read_ok = reader()
        except Exception as error:
            raise EccDesignReadError(
                f"ECC failed to read {input_kind} input: {input_path}"
            ) from error
        if not read_ok:
            raise EccDesignReadError(f"ECC failed to read {input_kind} input: {input_path}")

    if step.name == StepEnum.SYNTHESIS.value or not is_eda_exist():
        return None
    def_path = _existing_input_path(step.input.def_)
    verilog_path = _existing_input_path(step.input.verilog)
    binary = step.input.db
    if not (def_path or verilog_path or (binary and Path(binary).is_file())):
        return None

    ecc_module = EccDbModule()
    keep = False
    try:
        ecc_module.init_config(
            db_config=workspace.config.get("db") or "",
            output_dir=step.data.dir or "",
            feature_dir=step.feature.dir or "",
        )
        if binary is not None and ecc_module.is_db_data_exists(binary):
            require_design_read(
                "EccDB Binary v3", str(binary), lambda: ecc_module.load_data(binary)
            )
        else:
            ecc_module.init_techlef(workspace.pdk.tech or "")
            ecc_module.init_lefs(workspace.pdk.lefs)
            if def_path:
                require_design_read("DEF", def_path, lambda: ecc_module.read_def(def_path))
            elif verilog_path and step.name != StepEnum.LVS.value:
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


def get_eda_instance(
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> EccModule | None:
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
        prepare_timing_context(workspace, step, ecc_module)

        from chipcompiler.replay.capture import capture_native

        capture_native(ecc_module)

    return ecc_module


def save_data(
    workspace: Workspace,
    step: EccStep,
    ecc_module: EccModule,
    *,
    feature_step: bool = True,
) -> bool:
    """
    module is ecc module from db engine,
    eda instacnce may initialize data from this module if module has been set
    """
    if ecc_module is None:
        return False
    ecc_module.def_save(def_path=step.output.def_ or "")
    ecc_module.verilog_save(output_verilog=step.output.verilog or "")
    from chipcompiler.replay.capture import capture_native

    capture_native(ecc_module, final=True)
    if not publish_snapshot(workspace, step, ecc_module):
        return False
    ecc_module.feature_sammry(json_path=step.feature.db or "")
    if feature_step:
        ecc_module.feature_step(step=step.name, json_path=step.feature.step or "")

    ecc_module.report_summary(path=step.report.db or "")

    # update parameters
    db_json = json_read(step.feature.db or "")
    if len(db_json) > 0:
        from chipcompiler.data.parameter import save_parameter, update_parameters

        die_bounding_width = db_json.get("Design Layout", {}).get("die_bounding_width", 0)
        die_bounding_height = db_json.get("Design Layout", {}).get("die_bounding_height", 0)
        die_area = db_json.get("Design Layout", {}).get("die_area", 0)

        core_bounding_width = db_json.get("Design Layout", {}).get("core_bounding_width", 0)
        core_bounding_height = db_json.get("Design Layout", {}).get("core_bounding_height", 0)
        core_area = db_json.get("Design Layout", {}).get("core_area", 0)

        margin = workspace.parameters.data.get("core", {}).get("margin", [0, 0])

        # Preserve the requested aspect ratio: site-aligned geometry is an
        # output, not a new input for the next floorplan stage.
        update_param = {
            "core": {
                "size": [core_bounding_width, core_bounding_height],
                "area": core_area,
                "bounding_box": (
                    f"({margin[0]} , {margin[1]}) "
                    f"({core_bounding_width + margin[0]} , {core_bounding_height + margin[1]})"
                ),
            },
        }
        # In die_util mode the realized die dimensions are outputs of the
        # geometry solver, not inputs: re-pinning "[params.die] size" would
        # make every later config refresh force die_size and invalidate the
        # utilization the floorplan just consumed. Only die_size workspaces
        # keep the explicit-size pin.
        floorplan_mode = None
        try:
            floorplan_config = json_read(workspace.config[StepEnum.FLOORPLAN.value])
            floorplan_mode = (floorplan_config.get("die_builder") or {}).get("mode")
        except (OSError, ValueError, KeyError):
            floorplan_mode = None
        if floorplan_mode != "die_util":
            update_param = {
                "die": {"size": [die_bounding_width, die_bounding_height], "area": die_area},
                **update_param,
            }

        update_parameters(parameters_src=update_param, parameters_target=workspace.parameters.data)
        if not save_parameter(workspace.parameters):
            workspace.logger.error("Failed to persist updated parameters after %s", step.name)

    return True


def run_step(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    if not is_eda_exist():
        return False

    state = False
    match step.name:
        case StepEnum.PRE_FLOORPLAN.value:
            state = run_pre_floorplan(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.POST_FLOORPLAN.value:
            state = run_post_floorplan(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.CTS.value:
            state = run_cts(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.ROUTING.value:
            state = run_routing(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.DRC.value:
            state = run_drc(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.ANTENNA_CHECK.value:
            from chipcompiler.tools.ecc.antenna import run_antenna_check

            state = run_antenna_check(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.LVS.value:
            state = run_lvs(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.FILLER.value:
            state = run_filler(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.HARDEN.value:
            state = run_harden(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.DEFVIEW.value:
            from chipcompiler.tools.ecc.defview import run_defview

            state = run_defview(workspace=workspace, step=step, ecc_module=ecc_module)

        case StepEnum.RCX.value:
            state = run_rcx(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.STA.value:
            from .sta_parallel import run_parallel_sta, sta_workers

            workers = sta_workers(workspace, step)
            if workers > 1:
                state = run_parallel_sta(workspace, step, ecc_module, workers)
            else:
                state = run_sta(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.POWER_ANALYSIS.value:
            state = run_power_analysis(workspace=workspace, step=step, ecc_module=ecc_module)
        case StepEnum.EMIR.value:
            from chipcompiler.tools.ecc.emir import run_emir

            state = run_emir(workspace=workspace, step=step, ecc_module=ecc_module)

    return state


def run_analysis(workspace: Workspace, step: EccStep, subflow: EccSubFlow):
    if not workspace.parameters.data.get("run_analysis", True):
        return

    # save metrics
    build_step_metrics(workspace=workspace, step=step, subflow=subflow)

    # do checklist
    checklist = EccChecklist(workspace=workspace, workspace_step=step)
    checklist.check()


def run_cts(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    """
    run CTS
    """
    result = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        ecc_module.update_sta_data_config(
            db_config=workspace.config.get("db", ""),
            output_dir=step.data.dir or "",
            lib_paths=[*workspace.pdk.libs],
            sdc_path=step_tcl_path(workspace, step) or "",
        )
        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        if not ecc_module.run_cts(
            config=workspace.config.get(f"{StepEnum.CTS.value}", ""),
            output=(step.data.steps or {}).get(StepEnum.CTS.value, ""),
            step_json=step.feature.step,
            capture_clock_tree=(clock_tree_stage_for_step(workspace, step.name) == "cts"),
        ):
            workspace.logger.error("CTS failed")
            sub_flow.update_step(step_name=EccSubFlowEnum.run_CTS.value, state=StateEnum.Imcomplete)
            return False

        ecc_module.report_cts(output=(step.data.steps or {}).get(StepEnum.CTS.value, ""))

        ecc_module.feature_cts_map(json_path=step.feature.map or "")

        sub_flow.update_step(step_name=EccSubFlowEnum.run_CTS.value, state=StateEnum.Success)

        if not save_cts_timing_feature_facts(step, ecc_module.feature_cts_timing()):
            workspace.logger.error("Failed to persist CTS timing feature facts")
            return False

        result = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
        )

        if not result:
            return False
        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return result


def run_routing(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    """
    run routing
    """
    result = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        # Timing-driven routing is self-contained in iRT: RTInterface builds its
        # own timing engine from the shared db config (lib paths, SDC), so no
        # Python-side STA lifecycle is needed before run_routing.
        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        ecc_module.run_routing(
            config=workspace.config.get(StepEnum.ROUTING.value, ""),
            step_json=step.feature.step,
        )

        sub_flow.update_step(step_name=EccSubFlowEnum.run_routing.value, state=StateEnum.Success)

        result = save_data(workspace=workspace, step=step, ecc_module=ecc_module)

        if not result:
            return False
        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return result


def run_drc(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    """
    run chip drc
    """
    result = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        data_dir = (step.data.steps or {}).get(StepEnum.DRC.value)
        if not data_dir:
            workspace.logger.error("DRC data directory is not configured")
            return False
        (Path(data_dir) / "violation_map.json").unlink(missing_ok=True)
        if step.feature.step is not None:
            Path(step.feature.step).unlink(missing_ok=True)
        ecc_module.init_drc(output_dir=data_dir)
        ecc_module.run_drc()
        ecc_module.destroy_drc()
        if not populate_drc_pack(step, ecc_module):
            workspace.logger.error("Failed to embed DRC violations in the snapshot")
            return False

        sub_flow.update_step(step_name=EccSubFlowEnum.run_DRC.value, state=StateEnum.Success)

        result = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        if not result:
            return False
        if not save_drc_feature(step):
            workspace.logger.error("Failed to save DRC feature: %s", step.feature.step)
            return False

        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return result


def run_lvs(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    """
    run chip lvs
    """
    result = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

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
        ecc_module.init_lvs(output_dir=(step.data.steps or {}).get(StepEnum.LVS.value, ""))
        ecc_module.run_lvs()
        ecc_module.destroy_lvs()

        result = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        if not result:
            return False

        if not copy_lvs_outputs(workspace=workspace, step=step):
            sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Imcomplete)
            sub_flow.update_step(
                step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Imcomplete
            )
            workspace.logger.error("LVS produced no report (ilvs.json): %s", step.feature.step)
            return False

        sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Success)
        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return result


def run_filler(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    """
    run placement filler
    """
    result = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        ecc_module.init_mj(output_dir=(step.data.steps or {}).get(StepEnum.FILLER.value, ""))
        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        ecc_module.run_filler(config=workspace.config.get(f"{StepEnum.FILLER.value}", ""))
        ecc_module.destroy_mj()

        sub_flow.update_step(step_name=EccSubFlowEnum.run_filler.value, state=StateEnum.Success)

        ecc_module.gds_save(
            output_path=step.output.gds or "",
            layer_map_path=workspace.pdk.mapping_file or "",
        )
        if not merge_pdk_cell_layouts(workspace, step):
            return False
        if clock_tree_stage_for_step(workspace, step.name) == "filler":
            try:
                capture_filler_clock_tree(workspace, step, ecc_module)
            except ClockTreeCaptureError as exc:
                ecc_module.clear_clock_tree()
                workspace.logger.warning("Filler clock tree was not captured: %s", exc)
        result = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
        )

        if not result:
            return False
        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return result


def run_pre_floorplan(
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> bool:
    """Run the simple floorplan without loading macro locations."""
    result = False
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        clock_name = workspace.parameters.data.get("clock", "")
        if clock_name:
            ecc_module.set_net(net_name=clock_name, net_type="CLOCK")
            sub_flow.update_step(
                step_name=EccSubFlowEnum.set_clock_net.value, state=StateEnum.Success
            )

        floorplan_config = os.fspath(workspace.config.get(StepEnum.FLOORPLAN.value, ""))
        floorplan_path = Path(floorplan_config)
        simple_floorplan_config = os.fspath(
            floorplan_path.with_stem(f"{floorplan_path.stem}_simple")
        )
        simple_floorplan = json_read(floorplan_config)
        simple_floorplan["macro_placer"].pop("mode", None)
        simple_floorplan["macro_placer"]["file_path"] = ""
        json_write(simple_floorplan_config, simple_floorplan)

        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        ecc_module.init_fp(config=simple_floorplan_config)
        ecc_module.run_simple_fp()
        ecc_module.destroy_fp()
        sub_flow.update_step(step_name=EccSubFlowEnum.init_floorplan.value, state=StateEnum.Success)

        result = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        if not result:
            return False
        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

    return result


def run_post_floorplan(
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> bool:
    """Run complete floorplanning with the macro-location file."""
    result = False
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        floorplan_config = os.fspath(workspace.config.get(StepEnum.FLOORPLAN.value, ""))
        floorplan = json_read(floorplan_config)
        floorplan["macro_placer"].pop("mode", None)
        floorplan["macro_placer"]["file_path"] = os.fspath(
            workspace.config.get("macro_location", "")
        )
        json_write(floorplan_config, floorplan)

        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        ecc_module.init_fp(config=floorplan_config)
        ecc_module.run_fp()
        sub_flow.update_step(step_name=EccSubFlowEnum.create_tracks.value, state=StateEnum.Success)
        sub_flow.update_step(step_name=EccSubFlowEnum.place_io_pins.value, state=StateEnum.Success)
        sub_flow.update_step(step_name=EccSubFlowEnum.tap_cell.value, state=StateEnum.Success)
        sub_flow.update_step(step_name=EccSubFlowEnum.PDN.value, state=StateEnum.Success)

        ecc_module.destroy_fp()

        if clock_tree_stage_for_step(workspace, step.name) == "post_floorplan":
            ecc_module.capture_clock_tree_topology("post_floorplan")

        result = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        if not result:
            return False
        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

        run_analysis(workspace=workspace, step=step, subflow=sub_flow)

    return result


def run_harden(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if ecc_module is None:
        return False
    sub_flow.update_step(EccSubFlowEnum.load_data.value, StateEnum.Success)

    items = collect_sta_signoff_items(workspace, step)
    if typical_signoff_item(items) is None:
        workspace.logger.error("No TYP/TYPICAL signoff STA item found for harden")
        return False
    sta_config = sta_config_path(workspace)
    if sta_config is None:
        workspace.logger.error("Harden STA configuration is not configured")
        return False
    from chipcompiler.replay.capture import capture_native
    from chipcompiler.tools.ecc.harden_layout import save_harden_layout

    export_harden_views(workspace, step, ecc_module, items, sta_config)
    if not merge_pdk_cell_layouts(workspace, step):
        return False
    if not publish_snapshot(workspace, step, ecc_module):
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
