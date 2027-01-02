#!/usr/bin/env python
import os
from collections.abc import Callable
from pathlib import Path

from chipcompiler.data.flow.selection import resolve_skip_steps
from chipcompiler.data.types import StateEnum, StepEnum, ToolName
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.macro_location import (
    clear_ifp_macro_placement_provenance,
    has_valid_ifp_macro_placement_provenance,
    macro_engine,
    macro_placements,
    manual_macro_location_ready,
    manual_placement_required,
    record_ifp_macro_placement_provenance,
)
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.io_cell_placement import io_cell_placement_file
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage, run_native_lifecycle
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum
from chipcompiler.utility import json_read, json_write
from chipcompiler.utility.compressed_io import move_file_atomic
from chipcompiler.utility.path import path_text

from .operations import StepOperations
from .pdn import prepare_post_floorplan_mesh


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


def _use_pre_floorplan_ifp_protection(workspace: Workspace) -> bool:
    """Enable iFP protection in pre-floorplan when automatic iFP macro placement will run."""
    if (
        manual_placement_required(workspace)
        or macro_placements(workspace)
        or macro_engine(workspace) != "ifp"
    ):
        return False
    if workspace.flow.steps():
        return workspace.flow.has_step(StepEnum.MACRO_PLACEMENT)
    flow_cfg = workspace.parameters.data.get("_flow")
    return StepEnum.MACRO_PLACEMENT.value not in resolve_skip_steps(
        flow_cfg if isinstance(flow_cfg, dict) else None
    )


def run_pre_floorplan(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
) -> bool:
    """Run the simple floorplan without loading macro locations."""
    result = False
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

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
        io_cell_placement_file(simple_floorplan, floorplan_path.parent)
        use_ifp_protection = _use_pre_floorplan_ifp_protection(workspace)
        apply_macro_placer_runtime_fields(
            workspace, simple_floorplan, enable_ifp_protection=use_ifp_protection
        )
        simple_floorplan["macro_placer"]["file_path"] = ""
        json_write(simple_floorplan_config, simple_floorplan)

        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        if not run_native_lifecycle(
            lambda: ecc_module.init_fp(config=simple_floorplan_config),
            ecc_module.run_simple_fp,
            ecc_module.destroy_fp,
        ):
            sub_flow.update_step(
                step_name=EccSubFlowEnum.init_floorplan.value, state=StateEnum.Imcomplete
            )
            return False
        sub_flow.update_step(step_name=EccSubFlowEnum.init_floorplan.value, state=StateEnum.Success)

        result = ops.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        return finalize_save_stage(sub_flow, saved=result)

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


MacroPlacer = Callable[[Workspace, EccStep, ECCToolsModule], bool]


def run_macro_placement(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
    placeopt: MacroPlacer | None = None,
) -> bool:
    """Run macro-only placement between the two floorplan phases."""
    clear_ifp_macro_placement_provenance(workspace)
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
    if manual:
        workspace.logger.info(
            "macro.placements set (%d entries), skipping automatic macro placement, using %s",
            len(manual),
            location,
        )
    else:
        if macro_engine(workspace) == ToolName.PLACEOPT:
            # PlaceOpt writes --macro-tcl, closes the input DB and publishes the
            # reloaded design itself. Never save or query the old handle again.
            if placeopt is None:
                raise RuntimeError("PlaceOpt macro placement requires the ECC tool entry point")
            placed = placeopt(workspace, step, ecc_module)
            sub_flow.update_step(
                step_name=EccSubFlowEnum.macro_place.value,
                state=StateEnum.Success if placed else StateEnum.Imcomplete,
            )
            return finalize_save_stage(sub_flow, saved=placed)
        placed = _run_ifp_macro_placement(workspace, step, ecc_module)
        if not placed or not ecc_module.tcl_save(location):
            sub_flow.update_step(
                step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Imcomplete
            )
            return False
        record_ifp_macro_placement_provenance(workspace)

    sub_flow.update_step(step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Success)
    saved = ops.save_data(workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False)
    return finalize_save_stage(sub_flow, saved=saved)


def run_post_floorplan(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule | None = None,
    *,
    ops: StepOperations,
) -> bool:
    """Run complete floorplanning with the macro-location file."""
    result = False
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)

    ecc_module = ops.get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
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
        floorplan["macro_placer"]["file_path"] = os.fspath(
            workspace.config.get("macro_location", "")
        )
        use_mesh_copy = prepare_post_floorplan_mesh(workspace, step, floorplan)
        post_floorplan_config = floorplan_config
        if use_ifp_protection or use_mesh_copy:
            floorplan_path = Path(floorplan_config)
            post_floorplan_config = os.fspath(
                floorplan_path.with_stem(f"{floorplan_path.stem}_post")
            )
        if not json_write(post_floorplan_config, floorplan):
            workspace.logger.error(
                "Failed to write post-floorplan config: %s", post_floorplan_config
            )
            return False

        from chipcompiler.replay.capture import anchor_native_capture

        anchor_native_capture()
        if not run_native_lifecycle(
            lambda: ecc_module.init_fp(config=post_floorplan_config),
            ecc_module.run_fp,
            ecc_module.destroy_fp,
        ):
            sub_flow.update_step(
                step_name=EccSubFlowEnum.create_tracks.value, state=StateEnum.Imcomplete
            )
            return False
        sub_flow.update_step(step_name=EccSubFlowEnum.create_tracks.value, state=StateEnum.Success)
        sub_flow.update_step(step_name=EccSubFlowEnum.place_io_pins.value, state=StateEnum.Success)
        sub_flow.update_step(step_name=EccSubFlowEnum.tap_cell.value, state=StateEnum.Success)
        if pdn and published_ploc and pdn.is_file():
            move_file_atomic(pdn, published_ploc)
        sub_flow.update_step(step_name=EccSubFlowEnum.PDN.value, state=StateEnum.Success)

        result = ops.save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        return finalize_save_stage(
            sub_flow,
            saved=result,
            on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return result
