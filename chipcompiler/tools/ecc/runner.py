#!/usr/bin/env python
import os
from contextlib import contextmanager
from pathlib import Path

from chipcompiler.data import (
    EccStep,
    StateEnum,
    StepEnum,
    Workspace,
    WorkspaceStep,
)
from chipcompiler.data.workspace.macro_location import (
    clear_ifp_macro_placement_provenance,
    has_valid_ifp_macro_placement_provenance,
    macro_engine,
    macro_placements,
    manual_macro_location_ready,
    manual_placement_required,
    record_ifp_macro_placement_provenance,
    refresh_generated_macro_location,
)
from chipcompiler.tools.ecc.antenna import repair_antennas
from chipcompiler.tools.ecc.artifact_reuse import (
    can_reuse_input_bundle,
    existing_input_path,
    save_design_files,
)
from chipcompiler.tools.ecc.checklist import EccChecklist
from chipcompiler.tools.ecc.clock_tree import (
    ClockTreeCaptureError,
    capture_filler_clock_tree,
    clock_tree_stage_for_step,
)
from chipcompiler.tools.ecc.drc_artifacts import populate_drc_pack, save_drc_feature
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, EccModule
from chipcompiler.tools.ecc.gds_merge import GdsSaveError, export_step_gds
from chipcompiler.tools.ecc.harden import export_harden_views
from chipcompiler.tools.ecc.io_cell_placement import io_cell_placement_file
from chipcompiler.tools.ecc.layout_parameters import persist_layout_parameters
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage, run_native_lifecycle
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
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context, step_tcl_path
from chipcompiler.tools.ecc.utility import is_eda_exist
from chipcompiler.utility import json_read, json_write
from chipcompiler.utility.compressed_io import move_file_atomic
from chipcompiler.utility.path import path_text

ECCToolsPlot: type | None = None


class EccDesignReadError(RuntimeError):
    """Raised when ECC cannot construct a database from a design input."""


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
    def_path = existing_input_path(step.input.def_)
    verilog_path = existing_input_path(step.input.verilog)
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
    owned = ecc_module is None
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
        try:
            ecc_module.update_step_paths(
                output_dir=step.data.dir or "",
                feature_dir=step.feature.dir or "",
            )
            prepare_timing_context(workspace, step, ecc_module)

            from chipcompiler.replay.capture import capture_native

            capture_native(ecc_module)
        except BaseException:
            if owned:
                ecc_module.close()
            raise

    return ecc_module


def save_data(
    workspace: Workspace,
    step: EccStep,
    ecc_module: EccModule,
    *,
    feature_step: bool = True,
    reuse_inputs: bool = False,
) -> bool:
    if not write_data(
        workspace, step, ecc_module, reuse_inputs=reuse_inputs, feature_step=feature_step
    ):
        return False

    return persist_layout_parameters(workspace, step, json_read(step.feature.db or ""))


def write_data(
    workspace: Workspace,
    step: EccStep,
    module: EccModule,
    *,
    reuse_inputs: bool,
    feature_step: bool,
) -> bool:
    from chipcompiler.replay.capture import capture_native

    if failed := save_design_files(step, module, reuse_inputs=reuse_inputs):
        workspace.logger.error(f"Failed to write {failed} for %s", step.name)
        return False
    capture_native(module, final=True)
    if not save_eccdb_snapshot(workspace, step, module, reuse_inputs=reuse_inputs):
        return False
    if module.feature_sammry(json_path=step.feature.db or "") is False:
        workspace.logger.error("Failed to write database feature summary for %s", step.name)
        return False
    if (
        feature_step
        and module.feature_step(step=step.name, json_path=step.feature.step or "") is False
    ):
        workspace.logger.error("Failed to write step feature for %s", step.name)
        return False
    if module.report_summary(path=step.report.db or "") is False:
        workspace.logger.error("Failed to write database report for %s", step.name)
        return False
    return True


def run_step(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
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
    """Run CTS, then merge timing facts into the freshly published step feature."""
    from chipcompiler.replay.capture import anchor_native_capture

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if module is None:
        return False
    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)
    cts = EccSubFlowEnum.run_CTS
    output = (step.data.steps or {}).get(StepEnum.CTS.value, "")
    with _record_native_failure(sub_flow, cts):
        configured = module.update_sta_data_config(
            db_config=workspace.config.get("db", ""),
            output_dir=step.data.dir or "",
            lib_paths=[*workspace.pdk.libs],
            sdc_path=step_tcl_path(workspace, step) or "",
        )
        if configured is False:
            workspace.logger.error("Failed to configure CTS timing data")
            sub_flow.update_step(step_name=cts.value, state=StateEnum.Imcomplete)
            return False
        anchor_native_capture()
        if not module.run_cts(
            config=workspace.config.get(StepEnum.CTS.value, ""),
            output=output,
            step_json=step.feature.step,
            capture_clock_tree=clock_tree_stage_for_step(workspace, step.name) == "cts",
        ):
            workspace.logger.error("CTS failed")
            sub_flow.update_step(step_name=cts.value, state=StateEnum.Imcomplete)
            return False
        module.report_cts(output=output)
        module.feature_cts_map(json_path=step.feature.map or "")
        timing = module.feature_cts_timing()
    sub_flow.update_step(step_name=cts.value, state=StateEnum.Success)
    saved = False
    try:
        if not save_data(workspace=workspace, step=step, ecc_module=module):
            return False
        if not save_cts_timing_feature_facts(step, timing):
            workspace.logger.error("Failed to persist CTS timing feature facts")
            return False
        saved = True
    finally:
        sub_flow.update_step(
            step_name=EccSubFlowEnum.save_data.value,
            state=StateEnum.Success if saved else StateEnum.Imcomplete,
        )
    run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return True


@contextmanager
def _record_native_failure(subflow: EccSubFlow, *stages: EccSubFlowEnum):
    try:
        yield
    except Exception:
        for stage in stages:
            subflow.update_step(step_name=stage.value, state=StateEnum.Imcomplete)
        raise


def run_routing(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    # Timing-driven routing is self-contained in iRT: RTInterface builds its
    # own timing engine from the shared db config (lib paths, SDC), so no
    # Python-side STA lifecycle is needed before run_routing.
    from chipcompiler.replay.capture import anchor_native_capture

    anchor_native_capture()
    with _record_native_failure(sub_flow, EccSubFlowEnum.run_routing):
        ok = ecc_module.run_routing(
            config=workspace.config.get(StepEnum.ROUTING.value, ""),
            step_json=step.feature.step,
        )
    if ok is False:
        sub_flow.update_step(EccSubFlowEnum.run_routing.value, StateEnum.Imcomplete)
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.run_routing.value, state=StateEnum.Success)

    result = save_data(workspace=workspace, step=step, ecc_module=ecc_module)
    sub_flow.update_step(
        step_name=EccSubFlowEnum.save_data.value,
        state=StateEnum.Success if result else StateEnum.Imcomplete,
    )
    if not result:
        return False

    run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return result


def run_drc(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False
    reuse_inputs = can_reuse_input_bundle(step, ecc_module)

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
    with _record_native_failure(sub_flow, EccSubFlowEnum.run_DRC):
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
        workspace.logger.error("Failed to embed DRC violations in the snapshot")
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.run_DRC.value, state=StateEnum.Success)

    result = save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
        reuse_inputs=reuse_inputs,
    )
    if not result:
        return False
    if not save_drc_feature(step, violations=violations):
        workspace.logger.error("Failed to save DRC feature: %s", step.feature.step)
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

    run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return result


def run_lvs(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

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
    with _record_native_failure(sub_flow, EccSubFlowEnum.run_LVS):
        ecc_module.init_lvs(output_dir=(step.data.steps or {}).get(StepEnum.LVS.value, ""))
        try:
            ok = ecc_module.run_lvs()
        finally:
            ecc_module.destroy_lvs()
    if ok is False:
        sub_flow.update_step(EccSubFlowEnum.run_LVS.value, StateEnum.Imcomplete)
        return False

    result = save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
        reuse_inputs=reuse_inputs,
    )
    if not result:
        return False

    if not copy_lvs_outputs(workspace=workspace, step=step):
        sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Imcomplete)
        sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Imcomplete)
        workspace.logger.error("LVS produced no report (ilvs.json): %s", step.feature.step)
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Success)
    sub_flow.update_step(step_name=EccSubFlowEnum.save_data.value, state=StateEnum.Success)

    run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return result


def run_filler(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    from chipcompiler.replay.capture import anchor_native_capture

    with _record_native_failure(sub_flow, EccSubFlowEnum.run_filler):
        ecc_module.init_mj(output_dir=(step.data.steps or {}).get(StepEnum.FILLER.value, ""))
        try:
            anchor_native_capture()
            # Repair needs vacant sites. Both operations must use the same
            # database before any layout, netlist or GDS is published.
            repaired = repair_antennas(workspace, step, ecc_module)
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

    with _record_native_failure(sub_flow, EccSubFlowEnum.run_filler):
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
            ecc_module.clear_clock_tree()
            workspace.logger.warning("Filler clock tree was not captured: %s", exc)
    result = save_data(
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

    run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return result


def apply_macro_placer_runtime_fields(
    workspace: Workspace, floorplan: dict, *, enable_ifp_protection: bool = False
) -> dict:
    """Apply iFP protection and supply runtime metadata only when needed."""
    from chipcompiler.params.evidence import is_untouched_default

    mp = floorplan.setdefault("macro_placer", {})
    mp.pop("mode", None)
    protection_fields = ("adaptive_halo_spacing", "dynamic_halo", "sole_layer_blockage")
    if enable_ifp_protection:
        for key in protection_fields:
            mp.setdefault(key, True)
        # Disable the static routing halo for iFP protection.
        mp["macro_routing_halo"] = 0.0
    elif not any(mp.get(key) for key in protection_fields):
        for key in ("route_bottom_layer", "route_top_layer", "macro_placement_halo_explicit"):
            mp.pop(key, None)
        return floorplan

    routing_path = workspace.config.get(StepEnum.ROUTING.value)
    routing = json_read(routing_path).get("RT") if routing_path else None
    route = workspace.parameters.data.get("route", {})
    for bound in ("bottom", "top"):
        layer = routing.get(f"-{bound}_routing_layer") if isinstance(routing, dict) else None
        if not isinstance(layer, str) or not layer.strip():
            layer = route.get(f"{bound}_layer")
        key = f"route_{bound}_layer"
        if isinstance(layer, str) and layer.strip():
            mp[key] = layer.strip()
        else:
            mp.pop(key, None)

    halo = mp.get("macro_placement_halo")
    if halo is not None:
        mp["macro_placement_halo_explicit"] = not is_untouched_default(
            workspace, "floorplan.macro_placer.macro_placement_halo", None, halo
        )
    return floorplan


def run_pre_floorplan(
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> bool:
    """Run the simple floorplan without loading macro locations."""
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    clock_name = workspace.parameters.data.get("clock", "")
    if clock_name:
        ecc_module.set_net(net_name=clock_name, net_type="CLOCK")
        sub_flow.update_step(step_name=EccSubFlowEnum.set_clock_net.value, state=StateEnum.Success)

    floorplan_config = os.fspath(workspace.config.get(StepEnum.FLOORPLAN.value, ""))
    floorplan_path = Path(floorplan_config)
    simple_floorplan_config = os.fspath(floorplan_path.with_stem(f"{floorplan_path.stem}_simple"))
    simple_floorplan = json_read(floorplan_config)
    io_cell_placement_file(simple_floorplan, floorplan_path.parent)
    apply_macro_placer_runtime_fields(workspace, simple_floorplan)
    simple_floorplan["macro_placer"]["file_path"] = ""
    json_write(simple_floorplan_config, simple_floorplan)

    from chipcompiler.replay.capture import anchor_native_capture

    anchor_native_capture()
    with _record_native_failure(sub_flow, EccSubFlowEnum.init_floorplan):
        ecc_module.init_fp(config=simple_floorplan_config)
        try:
            ok = ecc_module.run_simple_fp()
        finally:
            ecc_module.destroy_fp()
    if ok is False:
        sub_flow.update_step(EccSubFlowEnum.init_floorplan.value, StateEnum.Imcomplete)
        return False
    sub_flow.update_step(step_name=EccSubFlowEnum.init_floorplan.value, state=StateEnum.Success)

    result = save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
    )
    sub_flow.update_step(
        step_name=EccSubFlowEnum.save_data.value,
        state=StateEnum.Success if result else StateEnum.Imcomplete,
    )
    if not result:
        return False
    return result


def _rebase_io_placer_paths(io_placer: dict, config_dir: Path) -> None:
    """Resolve relative IO paths against the shared floorplan config directory."""
    io_cell = io_placer.get("io_cell", {})
    for section, key in (
        (io_placer, "file_path"),
        (io_placer.get("io_pin", {}), "file_path"),
        (io_cell, "file_path"),
        (io_cell, "definition_file_path"),
    ):
        value = section.get(key)
        if isinstance(value, str) and value and not Path(value).is_absolute():
            section[key] = path_text(config_dir / value)


def _run_ifp_macro_placement(workspace: Workspace, step: EccStep, ecc_module: EccModule) -> bool:
    """Run native iFP macro placement without loading a Tcl handoff."""
    floorplan_config = workspace.config.get(StepEnum.FLOORPLAN.value)
    floorplan = json_read(floorplan_config) if floorplan_config else {}
    if not floorplan_config or not floorplan:
        workspace.logger.error("Missing or invalid iFP floorplan config: %s", floorplan_config)
        return False

    path = Path(floorplan_config)
    io_cell_placement_file(floorplan, path.parent)
    macro_config = path.with_stem(f"{path.stem}_macro")
    workdir = step.data.workdir_for(step.name)
    if workdir is not None:
        macro_config = workdir / macro_config.name
        floorplan.setdefault("ifp", {})["temp_directory_path"] = path_text(workdir)
    if macro_config.parent != path.parent:
        _rebase_io_placer_paths(floorplan.get("io_placer", {}), path.parent.resolve())
    apply_macro_placer_runtime_fields(workspace, floorplan, enable_ifp_protection=True)
    floorplan["macro_placer"]["file_path"] = ""
    if not json_write(macro_config, floorplan):
        workspace.logger.error("Failed to write iFP macro placement config: %s", macro_config)
        return False

    from chipcompiler.replay.capture import anchor_native_capture

    anchor_native_capture()
    return run_native_lifecycle(
        lambda: ecc_module.init_fp(config=os.fspath(macro_config)),
        lambda: bool(ecc_module.run_macro_placement()),
        ecc_module.destroy_fp,
    )


def _run_dreamplace_macro_placement(
    workspace: Workspace, step: EccStep, ecc_module: EccModule
) -> bool:
    from chipcompiler.tools.ecc_dreamplace.utility import is_eda_exist as dreamplace_available

    if not dreamplace_available():
        workspace.logger.error("DreamPlace tools not available for step %s", step.name)
        return False

    from chipcompiler.tools.ecc_dreamplace.builder import step_config_path, write_step_config
    from chipcompiler.tools.ecc_dreamplace.module import DreamplaceModule

    # Ensure the DreamPlace step config exists before execution.
    if step.directory is not None and not step_config_path(workspace, step).is_file():
        write_step_config(workspace, step)
    return DreamplaceModule(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        input_def=step.input.def_,
        input_verilog=step.input.verilog,
        output_def=step.output.def_,
        output_verilog=step.output.verilog,
    ).run_macro_placement()


def run_macro_placement(
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> bool:
    """Run macro-only placement between the two floorplan phases."""
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if ecc_module is None:
        return False
    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    manual = macro_placements(workspace)
    if manual_placement_required(workspace) and not manual_macro_location_ready(workspace):
        workspace.logger.error(
            "Manual macro placement is required, but macro.placements and %s are not "
            "configured. Complete macro placement in Chip Viewer or run `ecc macro`, "
            "then rerun macro_placement.",
            workspace.config.get("macro_location", "config/macro_location.tcl"),
        )
        sub_flow.update_step(step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Imcomplete)
        return False

    location = workspace.config.get("macro_location", "")
    engine = None if manual else macro_engine(workspace)
    if manual:
        from chipcompiler.tools.ecc.macro_placement import apply_manual_placements

        with _record_native_failure(sub_flow, EccSubFlowEnum.macro_place):
            apply_manual_placements(ecc_module.eccdb_database, manual)
        workspace.logger.info(
            "macro.placements set (%d entries), skipping automatic macro placement, using %s",
            len(manual),
            location,
        )
    else:
        if engine == "dreamplace":
            placed = _run_dreamplace_macro_placement(workspace, step, ecc_module)
        else:
            placed = _run_ifp_macro_placement(workspace, step, ecc_module)
        if not placed:
            sub_flow.update_step(
                step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Imcomplete
            )
            return False

    sub_flow.update_step(step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Success)
    with _record_native_failure(sub_flow, EccSubFlowEnum.save_data):
        saved = save_data(workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False)
        # Publish the post-floorplan handoff only after saving this placement.
        if saved:
            if manual:
                refresh_generated_macro_location(workspace)
            elif not ecc_module.tcl_save(location):
                saved = False
            elif engine == "ifp":
                record_ifp_macro_placement_provenance(workspace)
            else:
                clear_ifp_macro_placement_provenance(workspace)
    return finalize_save_stage(sub_flow, saved=saved)


def run_post_floorplan(
    workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None
) -> bool:
    """Run complete floorplanning with the macro-location file."""
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    fp = step.data.steps.get(step.name)
    pdn = fp / "pdn_generator/power.ploc" if fp else None
    published_ploc = fp.parents[1] / "output/power.ploc" if fp else None
    if pdn and published_ploc:
        for stale in (published_ploc, pdn):
            stale.unlink(missing_ok=True)
    floorplan_config = os.fspath(workspace.config.get(StepEnum.FLOORPLAN.value, ""))
    floorplan = json_read(floorplan_config)
    io_cell_placement_file(floorplan, Path(floorplan_config).parent)
    use_ifp_protection = has_valid_ifp_macro_placement_provenance(workspace)
    apply_macro_placer_runtime_fields(
        workspace, floorplan, enable_ifp_protection=use_ifp_protection
    )
    floorplan["macro_placer"]["file_path"] = os.fspath(workspace.config.get("macro_location", ""))
    post_floorplan_config = floorplan_config
    if use_ifp_protection:
        floorplan_path = Path(floorplan_config)
        post_floorplan_config = os.fspath(floorplan_path.with_stem(f"{floorplan_path.stem}_post"))
    json_write(post_floorplan_config, floorplan)

    from chipcompiler.replay.capture import anchor_native_capture

    stages = (
        EccSubFlowEnum.create_tracks,
        EccSubFlowEnum.place_io_pins,
        EccSubFlowEnum.tap_cell,
        EccSubFlowEnum.PDN,
    )
    anchor_native_capture()
    with _record_native_failure(sub_flow, *stages):
        ok = run_native_lifecycle(
            lambda: ecc_module.init_fp(config=post_floorplan_config),
            ecc_module.run_fp,
            ecc_module.destroy_fp,
        )
    state = StateEnum.Imcomplete if ok is False else StateEnum.Success
    for stage in stages:
        sub_flow.update_step(step_name=stage.value, state=state)
    if ok is False:
        return False

    if pdn and published_ploc and pdn.is_file():
        move_file_atomic(pdn, published_ploc)
    if clock_tree_stage_for_step(workspace, step.name) == "post_floorplan":
        ecc_module.capture_clock_tree_topology("post_floorplan")

    result = save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
    )
    sub_flow.update_step(
        step_name=EccSubFlowEnum.save_data.value,
        state=StateEnum.Success if result else StateEnum.Imcomplete,
    )
    if not result:
        return False

    run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return result


def run_harden(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if ecc_module is None:
        return False
    reuse_inputs = can_reuse_input_bundle(step, ecc_module)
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

    with _record_native_failure(sub_flow, EccSubFlowEnum.run_harden):
        export_harden_views(workspace, step, ecc_module, items, sta_config)
    sub_flow.update_step(EccSubFlowEnum.run_harden.value, StateEnum.Success)
    force_full = not save_harden_layout(workspace, step, ecc_module, reuse_inputs=reuse_inputs)
    if force_full and os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") == "1":
        # Harden exports views without changing the physical database.
        capture_native(ecc_module, force_full=True)
    capture_native(
        ecc_module, final=True, subflow=EccSubFlowEnum.run_harden.value, force_full=force_full
    )
    run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return True
