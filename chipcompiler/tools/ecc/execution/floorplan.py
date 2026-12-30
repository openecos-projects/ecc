#!/usr/bin/env python
import os
from pathlib import Path

from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.layout import EccStep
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
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.io_cell_placement import io_cell_placement_file
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage, run_native_lifecycle
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from chipcompiler.utility import json_read, json_write
from chipcompiler.utility.compressed_io import move_file_atomic
from chipcompiler.utility.path import path_text

from ..clock_tree import clock_tree_stage_for_step
from ..lifecycle import record_native_failure
from .operations import StepOperations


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
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
) -> bool:
    """Run the simple floorplan without loading macro locations."""
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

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
    with record_native_failure(sub_flow, EccSubFlowEnum.init_floorplan):
        ecc_module.init_fp(config=simple_floorplan_config)
        try:
            ok = ecc_module.run_simple_fp()
        finally:
            ecc_module.destroy_fp()
    if ok is False:
        sub_flow.update_step(EccSubFlowEnum.init_floorplan.value, StateEnum.Imcomplete)
        return False
    sub_flow.update_step(step_name=EccSubFlowEnum.init_floorplan.value, state=StateEnum.Success)

    result = ops.save_data(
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


def _run_ifp_macro_placement(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule
) -> bool:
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
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule
) -> bool:
    from chipcompiler.tools.ecc_dreamplace.utility import is_eda_exist as dreamplace_available

    if not dreamplace_available():
        workspace.logger.error("DreamPlace tools not available for step %s", step.name)
        return False

    from chipcompiler.tools.ecc_dreamplace.config import step_config_path, write_step_config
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
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
) -> bool:
    """Run macro-only placement between the two floorplan phases."""
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)
    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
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

        with record_native_failure(sub_flow, EccSubFlowEnum.macro_place):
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
    with record_native_failure(sub_flow, EccSubFlowEnum.save_data):
        saved = ops.save_data(
            workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False
        )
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
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
) -> bool:
    """Run complete floorplanning with the macro-location file."""
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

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
    with record_native_failure(sub_flow, *stages):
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

    result = ops.save_data(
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

    ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return result
