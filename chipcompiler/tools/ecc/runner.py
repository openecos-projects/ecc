#!/usr/bin/env python
import os
from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path

from chipcompiler.data import (
    EccStep,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    Workspace,
    WorkspaceStep,
    workspace_config_key_path,
)
from chipcompiler.data.handshake import ParasiticsSource, load_request, parasitics_source
from chipcompiler.data.workspace.macro_location import (
    clear_ifp_macro_placement_provenance,
    has_valid_ifp_macro_placement_provenance,
    macro_engine,
    macro_placements,
    manual_macro_location_ready,
    manual_placement_required,
    record_ifp_macro_placement_provenance,
)
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.tools.ecc.checklist import EccChecklist
from chipcompiler.tools.ecc.clock_tree import (
    capture_filler_clock_tree,
    clock_tree_stage_for_step,
)
from chipcompiler.tools.ecc.cts_outputs import collect_cts_outputs
from chipcompiler.tools.ecc.drc_artifacts import discard_drc_outputs, save_drc_feature
from chipcompiler.tools.ecc.gds_merge import merge_pdk_cell_layouts
from chipcompiler.tools.ecc.geometry_dedup import deduplicate_step_geometry
from chipcompiler.tools.ecc.harden import export_harden_views
from chipcompiler.tools.ecc.io_cell_placement import io_cell_placement_file
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage, run_native_lifecycle
from chipcompiler.tools.ecc.lvs_artifacts import (
    copy_lvs_outputs as copy_lvs_outputs,
)
from chipcompiler.tools.ecc.lvs_artifacts import (
    wipe_stale_lvs_outputs,
)
from chipcompiler.tools.ecc.metrics import (
    build_metrics_power,
    build_step_metrics,
    save_cts_timing_feature_facts,
    save_rcx_spef_feature_facts,
)
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.power_artifacts import (
    discard_power_artifacts,
    publish_instance_power,
    publish_power_report,
    publish_power_summary,
)
from chipcompiler.tools.ecc.rcx_artifacts import (
    copy_rcx_spef_outputs,
    resolve_rcx_dirs,
    wipe_stale_spef_artifacts,
)
from chipcompiler.tools.ecc.sta_artifacts import discard_sta_outputs
from chipcompiler.tools.ecc.sta_qor import (
    POST_SYNTHESIS_STA_CORNER,
    sta_artifact_directory,
)
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context, step_tcl_path
from chipcompiler.tools.ecc.utility import is_eda_exist
from chipcompiler.utility import json_read, json_write
from chipcompiler.utility.compressed_io import move_file_atomic
from chipcompiler.utility.path import path_text

from .gds_provenance import provenance_path, record_filler_provenance
from .geometry_reuse import publish_reused_design_files, publish_reused_geometry
from .spef_io import resolve_corner_spef, supports_gzip_spef

ECCToolsPlot: type | None = None

_GEOMETRY_SNAPSHOT_STEPS = frozenset(
    {
        StepEnum.PRE_FLOORPLAN.value,
        StepEnum.MACRO_PLACEMENT.value,
        StepEnum.POST_FLOORPLAN.value,
        StepEnum.PLACEMENT.value,
        SkippableStepEnum.DIFF_OPT.value,
        StepEnum.DIFF_SIZING.value,
        StepEnum.CTS.value,
        SkippableStepEnum.TIMING_OPT.value,
        StepEnum.LEGALIZATION.value,
        StepEnum.ROUTING.value,
        StepEnum.DRC.value,
        StepEnum.LVS.value,
        StepEnum.FILLER.value,
        StepEnum.RCX.value,
        StepEnum.STA.value,
        StepEnum.ANTENNA_CHECK.value,
        StepEnum.POWER_ANALYSIS.value,
        StepEnum.EMIR.value,
    }
)


class EccDesignReadError(RuntimeError):
    """Raised when ECC cannot construct a database from a design input."""


def temperature_token(temperature) -> str:
    try:
        numeric = float(temperature)
        if numeric.is_integer():
            temperature = int(numeric)
    except (TypeError, ValueError):
        pass
    return str(temperature).replace("-", "m").replace(".", "p")


def _workspace_sta_config_path(workspace: Workspace) -> str | None:
    config_path = workspace_config_key_path(workspace.directory, StepEnum.STA.value)
    return os.fspath(config_path) if config_path is not None else None


def has_parasitics(workspace: Workspace, step: EccStep) -> bool:
    """Whether *step* has parasitics to read; see :func:`parasitics_source`."""
    return _parasitics_source(workspace, step) is not None


def _parasitics_source(workspace: Workspace, step: EccStep) -> ParasiticsSource | None:
    if step.directory is None:
        raise ValueError(f"{step.name} step directory is not configured")
    return parasitics_source(
        load_request(Path(step.directory)),
        declared_spef=getattr(getattr(workspace, "pdk", None), "spef", None),
    )


def collect_sta_signoff_items(workspace: Workspace, step: EccStep) -> list[dict]:
    sta_config = _workspace_sta_config_path(workspace)
    if sta_config is None:
        return []
    sta_data = json_read(sta_config)
    source = _parasitics_source(workspace, step)
    if source is None:
        raise ValueError(
            f"{step.name} has no parasitics: no successful upstream RCX run, no inherited RCX "
            "outputs and no declared design.spef"
        )
    declared_spef = getattr(getattr(workspace, "pdk", None), "spef", None)

    spef_design_name = workspace.design.top_module or workspace.design.name
    items = []

    for signoff_group in sta_data.get("signoff", []):
        for corner_name, rcx_corner_names in signoff_group.items():
            for rcx_corner_name in rcx_corner_names:
                liberty = select_liberty_group(
                    sta_data.get("liberty", []), corner_name, rcx_corner_name
                )
                if liberty is None:
                    workspace.logger.error(
                        "No Liberty group for %s/%s in %s", corner_name, rcx_corner_name, sta_config
                    )
                    return []
                temperature = liberty["temperature"]
                liberty_files = liberty["path"]
                spef_file = (
                    str(declared_spef)
                    if source.rcx_output_dir is None
                    else str(
                        resolve_corner_spef(
                            source.rcx_output_dir,
                            spef_design_name,
                            rcx_corner_name,
                            temperature_token(temperature),
                            accepted=source.accepted,
                        )
                    )
                )
                items.append(
                    {
                        "corner": corner_name,
                        "temperature": temperature,
                        "rcx_corner": rcx_corner_name,
                        "liberty_files": liberty_files,
                        "min_liberty_files": liberty.get("min_path", []),
                        "spef_file": spef_file,
                    }
                )

    return items


def typical_signoff_item(signoff_items: list[dict]) -> dict | None:
    return next(
        (
            item
            for item in signoff_items
            if item.get("corner") == "TYP" and item.get("rcx_corner") == "TYPICAL"
        ),
        None,
    )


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
        prepare_timing_context(workspace, step, ecc_module)

        from chipcompiler.replay.capture import capture_native

        capture_native(ecc_module)

    return ecc_module


def run_sta_without_spef(
    workspace: Workspace, step: WorkspaceStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Generate a netlist-level STA report after synthesis.

    STA is supplemental to synthesis, so callers can retain a successful
    synthesis result when this function returns ``False``.
    """
    # A rerun keeps the step directory, so drop the previously published STA
    # artifacts first; a failed STA rerun must not leave stale reports or
    # power summaries visible as current outputs.
    for root in (step.feature.dir, step.report.dir):
        if root:
            discard_sta_outputs(Path(root) / POST_SYNTHESIS_STA_CORNER)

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

        prepare_timing_context(workspace, step, ecc_module)
        sdc_path = step_tcl_path(workspace, step)
        assert sdc_path is not None  # The source constraint was validated above.

        ecc_module.run_timing(
            config=sta_config,
            work_dir=work_dir,
            report_dir=report_dir,
            feature_dir=feature_dir,
            lib_paths=liberty_paths,
            sdc_path=sdc_path,
            output_sdf=True,
            max_paths=workspace.parameters.data.get("sta_max_paths", 1000),
            corner=corner,
        )
    except Exception as exc:
        workspace.logger.warning("Post-synthesis STA failed; synthesis result is kept: %s", exc)
        return False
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
    geometry_dir = step.output.geometry
    if step.name not in _GEOMETRY_SNAPSHOT_STEPS or geometry_dir is None:
        return True

    exporter = getattr(getattr(ecc_module, "ecc", None), "export_geometry_drc_display", None)
    if publish_reused_geometry(workspace, step, drc_display_exporter=exporter):
        return True
    if not ecc_module.geometry_snapshot_save(
        output_dir=geometry_dir,
        thumbnail_path=step.output.image,
        include_drc=step.name == StepEnum.DRC.value,
        clock_tree_stage=clock_tree_stage_for_step(workspace, step.name),
        clock_tree_graph=clock_tree_graph,
    ):
        workspace.logger.error("Failed to write geometry snapshot for %s", step.name)
        return False
    geometry_manifest = step.output.geometry_manifest
    if geometry_manifest is None or not geometry_manifest.is_file():
        workspace.logger.error(
            "Geometry snapshot manifest is missing for %s: %s",
            step.name,
            geometry_manifest,
        )
        return False
    deduplicate_step_geometry(geometry_dir, workspace.directory)
    return True


def save_data(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    *,
    feature_step: bool = True,
    clock_tree_graph: dict | None = None,
) -> bool:
    """
    module is ecc module from db engine,
    eda instacnce may initialize data from this module if module has been set
    """
    if ecc_module is None:
        return False
    if not publish_reused_design_files(workspace, step):
        if ecc_module.def_save(def_path=step.output.def_ or "") is False:
            workspace.logger.error("Failed to write DEF for %s", step.name)
            return False
        if ecc_module.verilog_save(output_verilog=step.output.verilog or "") is False:
            workspace.logger.error("Failed to write Verilog for %s", step.name)
            return False
    from chipcompiler.replay.capture import capture_native

    capture_native(ecc_module, final=True)
    if not _save_geometry_snapshot(workspace, step, ecc_module, clock_tree_graph=clock_tree_graph):
        return False
    # View JSON serialization is intentionally skipped. The GUI reads the
    # geometry snapshot generated above instead.
    if ecc_module.feature_sammry(json_path=step.feature.db or "") is False:
        workspace.logger.error("Failed to write database feature summary for %s", step.name)
        return False
    if (
        feature_step
        and ecc_module.feature_step(step=step.name, json_path=step.feature.step or "") is False
    ):
        workspace.logger.error("Failed to write step feature for %s", step.name)
        return False

    if ecc_module.report_summary(path=step.report.db or "") is False:
        workspace.logger.error("Failed to write database report for %s", step.name)
        return False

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

        parameters = replace(workspace.parameters, data=deepcopy(workspace.parameters.data))
        update_parameters(parameters_src=update_param, parameters_target=parameters.data)
        if not save_parameter(parameters):
            workspace.logger.error("Failed to persist updated parameters after %s", step.name)
            return False
        workspace.parameters.data = parameters.data

    return True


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


def run_cts(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    """Run CTS and persist its design and timing artifacts."""
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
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
        if not save_data(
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

    run_analysis(workspace=workspace, step=step, subflow=sub_flow)
    return True


def run_routing(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """
    run routing
    """
    reslut = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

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

        reslut = save_data(workspace=workspace, step=step, ecc_module=ecc_module)
        return finalize_save_stage(
            sub_flow,
            saved=reslut,
            on_saved=lambda: run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return reslut


def run_drc(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    """
    run chip drc
    """
    discard_drc_outputs(step)
    reslut = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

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

        reslut = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        if not reslut:
            return finalize_save_stage(sub_flow, saved=False)
        if not save_drc_feature(step):
            workspace.logger.error("Failed to save DRC feature: %s", step.feature.step)
            return finalize_save_stage(sub_flow, saved=False)

        return finalize_save_stage(
            sub_flow,
            saved=True,
            on_saved=lambda: run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return reslut


def run_lvs(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    """
    run chip lvs
    """
    reslut = False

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
        if not run_native_lifecycle(
            lambda: ecc_module.init_lvs(
                output_dir=(step.data.steps or {}).get(StepEnum.LVS.value, "")
            ),
            ecc_module.run_lvs,
            ecc_module.destroy_lvs,
        ):
            sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Imcomplete)
            return False

        reslut = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        if not reslut:
            return finalize_save_stage(sub_flow, saved=False)

        if not copy_lvs_outputs(workspace=workspace, step=step):
            sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Imcomplete)
            workspace.logger.error("LVS produced no report (ilvs.json): %s", step.feature.step)
            return finalize_save_stage(sub_flow, saved=False)

        sub_flow.update_step(step_name=EccSubFlowEnum.run_LVS.value, state=StateEnum.Success)
        return finalize_save_stage(
            sub_flow,
            saved=True,
            on_saved=lambda: run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return reslut


def run_filler(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """
    run placement filler
    """
    reslut = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        from chipcompiler.replay.capture import anchor_native_capture

        repaired = False

        def _run_filler_and_repair() -> bool:
            nonlocal repaired
            if (
                ecc_module.run_filler(config=workspace.config.get(f"{StepEnum.FILLER.value}", ""))
                is False
            ):
                return False
            # Antenna repair belongs to the filler step so the checkers that
            # follow (LVS, DRC, antenna check) verify the repaired layout.
            from chipcompiler.tools.ecc.antenna import repair_antennas

            repaired = repair_antennas(workspace, step, ecc_module)
            if not repaired:
                workspace._runtime_publication_degraded = True
            return True

        if not run_native_lifecycle(
            lambda: ecc_module.init_mj(
                output_dir=(step.data.steps or {}).get(StepEnum.FILLER.value, "")
            ),
            _run_filler_and_repair,
            ecc_module.destroy_mj,
            before_run=anchor_native_capture,
        ):
            sub_flow.update_step(
                step_name=EccSubFlowEnum.run_filler.value, state=StateEnum.Imcomplete
            )
            return False

        sub_flow.update_step(step_name=EccSubFlowEnum.run_filler.value, state=StateEnum.Success)
        sub_flow.update_step(
            step_name=EccSubFlowEnum.repair_antenna.value,
            state=StateEnum.Success if repaired else StateEnum.Imcomplete,
        )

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
        reslut = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            clock_tree_graph=clock_tree_graph,
        )
        if reslut:
            record_filler_provenance(workspace, step)
        return finalize_save_stage(
            sub_flow,
            saved=reslut,
            on_saved=lambda: run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return reslut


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
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Run the simple floorplan without loading macro locations."""
    reslut = False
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
        io_cell_placement_file(simple_floorplan, floorplan_path.parent)
        apply_macro_placer_runtime_fields(workspace, simple_floorplan)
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

        reslut = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        return finalize_save_stage(sub_flow, saved=reslut)

    return reslut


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
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Run macro-only placement between the two floorplan phases."""
    clear_ifp_macro_placement_provenance(workspace)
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
    if manual:
        workspace.logger.info(
            "macro.placements set (%d entries), skipping automatic macro placement, using %s",
            len(manual),
            location,
        )
    else:
        engine = macro_engine(workspace)
        if engine == "dreamplace":
            placed = _run_dreamplace_macro_placement(workspace, step, ecc_module)
        else:
            placed = _run_ifp_macro_placement(workspace, step, ecc_module)
        if not placed or not ecc_module.tcl_save(location):
            sub_flow.update_step(
                step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Imcomplete
            )
            return False
        if engine == "ifp":
            record_ifp_macro_placement_provenance(workspace)

    sub_flow.update_step(step_name=EccSubFlowEnum.macro_place.value, state=StateEnum.Success)
    saved = save_data(workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False)
    return finalize_save_stage(sub_flow, saved=saved)


def run_post_floorplan(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Run complete floorplanning with the macro-location file."""
    reslut = False
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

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
        post_floorplan_config = floorplan_config
        if use_ifp_protection:
            floorplan_path = Path(floorplan_config)
            post_floorplan_config = os.fspath(
                floorplan_path.with_stem(f"{floorplan_path.stem}_post")
            )
        json_write(post_floorplan_config, floorplan)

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

        reslut = save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        )
        return finalize_save_stage(
            sub_flow,
            saved=reslut,
            on_saved=lambda: run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return reslut


def run_rcx(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    """
    run rcx
    """
    result = False

    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)

    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is not None:
        sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

        # A rerun keeps the step directory, so drop previously extracted SPEFs
        # first; stale artifacts left behind by an earlier run must not be
        # mistaken for fresh extraction output.
        data_dir, _ = resolve_rcx_dirs(workspace, step)
        if data_dir is not None:
            wipe_stale_spef_artifacts(data_dir)

        try:
            config = workspace.config.get(StepEnum.RCX.value, "")
            if config and data_dir is not None:
                from .rcx_artifacts import execution_rcx_config

                config = execution_rcx_config(
                    Path(config),
                    data_dir,
                    compress=supports_gzip_spef(getattr(ecc_module, "ecc", None)),
                )
            if not ecc_module.init_rcx(config=config):
                workspace.logger.error("Failed to initialize RCX extraction")
                sub_flow.update_step(
                    step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete
                )
                return False
            from chipcompiler.replay.capture import anchor_native_capture

            anchor_native_capture()
            if not ecc_module.run_rcx():
                workspace.logger.error("RCX extraction failed")
                sub_flow.update_step(
                    step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete
                )
                return False
        finally:
            try:
                ecc_module.destroy_rcx()
            except Exception as exc:
                workspace.logger.error("Failed to release the RCX extractor: %s", exc)

        if not copy_rcx_spef_outputs(workspace, step):
            sub_flow.update_step(step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Imcomplete)
            return False
        sub_flow.update_step(step_name=EccSubFlowEnum.run_rcx.value, state=StateEnum.Success)

        if not save_data(
            workspace=workspace,
            step=step,
            ecc_module=ecc_module,
            feature_step=False,
        ):
            workspace.logger.error("Failed to save RCX data")
            return finalize_save_stage(sub_flow, saved=False)
        if not save_rcx_spef_feature_facts(workspace=workspace, step=step):
            workspace.logger.error("Failed to persist RCX SPEF feature facts")
            return finalize_save_stage(sub_flow, saved=False)

        return finalize_save_stage(
            sub_flow,
            saved=True,
            on_saved=lambda: run_analysis(workspace=workspace, step=step, subflow=sub_flow),
        )

    return result


def run_power_analysis(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Run iPW power analysis and release its native resources."""
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        return False

    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)
    signoff_items = collect_sta_signoff_items(workspace, step)
    if not signoff_items:
        workspace.logger.error("No signoff STA items found for power analysis")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    # iPW produces one report, so use the same TYP/TYPICAL scenario as the SDC.
    power_item = typical_signoff_item(signoff_items)
    if power_item is None:
        workspace.logger.error("No TYP/TYPICAL signoff STA item found for power analysis")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False
    liberty_files = power_item["liberty_files"]
    spef_file = power_item["spef_file"]
    if not workspace.pdk.sdc or not os.path.exists(workspace.pdk.sdc):
        workspace.logger.error("Power SDC does not exist: %s", workspace.pdk.sdc)
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False
    if not os.path.exists(spef_file):
        workspace.logger.error("Power SPEF does not exist: %s", spef_file)
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False
    missing_liberty_files = [lib_path for lib_path in liberty_files if not os.path.exists(lib_path)]
    if not liberty_files or missing_liberty_files:
        workspace.logger.error(
            "Power liberty does not exist: %s; missing: %s",
            liberty_files,
            missing_liberty_files,
        )
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    power_data_dir = (step.data.steps or {}).get(StepEnum.POWER_ANALYSIS.value, "")
    if not power_data_dir:
        workspace.logger.error("Power analysis data directory is not configured")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    power_feature_dir = step.feature.dir
    if not power_feature_dir:
        workspace.logger.error("Power analysis feature directory is not configured")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    power_report_path = step.report.step
    if power_report_path is None:
        workspace.logger.error("Power analysis report path is not configured")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    # Replay owns its spatial power evidence even when layout snapshots are disabled.
    geometry_dir = step.output.dir / "geometry" if step.output.dir else step.output.geometry
    discard_power_artifacts(power_data_dir, power_feature_dir, power_report_path, geometry_dir)

    if not ecc_module.init_pw(
        output_dir=power_data_dir,
        lib_paths=liberty_files,
        sdc_path=step_tcl_path(workspace, step) or "",
        spef_path=spef_file,
        replay_geometry_dir=(
            str(geometry_dir / "power")
            if geometry_dir and os.environ.get("ECC_REPLAY_CAPTURE_DIR")
            else ""
        ),
    ):
        workspace.logger.error("Failed to initialize power analysis")
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    try:
        from chipcompiler.replay.events import analysis_event

        analysis_event("power_analysis_started", "run power analysis")
        if not ecc_module.run_pw():
            analysis_event("power_analysis_failed", "run power analysis")
            workspace.logger.error("Power analysis failed")
            sub_flow.update_step(
                step_name=EccSubFlowEnum.run_power_analysis.value,
                state=StateEnum.Imcomplete,
            )
            return False

        analysis_event("power_analysis_completed", "run power analysis")
    finally:
        ecc_module.destroy_pw()

    try:
        supports = getattr(getattr(ecc_module, "ecc", None), "supports_gzip_instance_power", None)
        publish_instance_power(
            Path(power_data_dir),
            Path(power_feature_dir).parent / "output",
            compress=callable(supports) and supports() is True,
        )
        published = publish_power_report(power_data_dir, power_report_path)
        publish_power_summary(power_data_dir, power_feature_dir, report_path=published)
    except (FileNotFoundError, OSError, ValueError) as error:
        workspace.logger.error("Power analysis artifact publication failed: %s", error)
        sub_flow.update_step(
            step_name=EccSubFlowEnum.run_power_analysis.value,
            state=StateEnum.Imcomplete,
        )
        return False

    if build_metrics_power(workspace, step) is None:
        workspace.logger.error("Failed to save power QoR metrics")
        return False

    sub_flow.update_step(
        step_name=EccSubFlowEnum.run_power_analysis.value,
        state=StateEnum.Success,
    )

    saved = save_data(workspace=workspace, step=step, ecc_module=ecc_module, feature_step=False)
    return finalize_save_stage(
        sub_flow,
        saved=saved,
        on_saved=lambda: run_analysis(workspace=workspace, step=step, subflow=sub_flow),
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
    """
    run sta
    """
    module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)
    if module is None:
        return False
    from .sta_parallel import run_timing_corner

    return run_prepared_sta(workspace, step, module, partial(run_timing_corner, module))


def run_prepared_sta(workspace, step, ecc_module, execute_corner) -> bool:
    sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    signoff_items = collect_sta_signoff_items(workspace, step)
    if not signoff_items:
        workspace.logger.error("No signoff STA items found")
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
        return False
    sta_config = _workspace_sta_config_path(workspace)
    if sta_config is None:
        workspace.logger.error("workspace STA config path is not configured")
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
        return False

    if not workspace.pdk.sdc or not os.path.exists(workspace.pdk.sdc):
        workspace.logger.error("STA SDC does not exist: %s", workspace.pdk.sdc)
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
        return False

    # Use the current iDB's instantiated PAD cells, not loaded IO libraries or stale features.
    if not ecc_module.feature_sammry(json_path=step.feature.db or ""):
        raise RuntimeError("Cannot export current iDB IO-cell count for signoff SDC")
    has_io_cells = json_read(step.feature.db or "")["Instances"]["iopads"]["num"] > 0
    generate_timing_scripts(workspace, has_io_cells=has_io_cells)

    for signoff_item in signoff_items:
        corner_name = signoff_item["corner"]
        temperature = signoff_item["temperature"]
        rcx_corner_name = signoff_item["rcx_corner"]
        liberty_files = signoff_item["liberty_files"]
        min_liberty_files = signoff_item.get("min_liberty_files", [])
        spef_file = signoff_item["spef_file"]

        if not os.path.exists(spef_file):
            workspace.logger.error(
                "STA SPEF does not exist for %s/%s at %sC: %s",
                corner_name,
                rcx_corner_name,
                temperature,
                spef_file,
            )
            sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
            return False

        missing_liberty_files = [
            lib_path
            for lib_path in [*liberty_files, *min_liberty_files]
            if not os.path.exists(lib_path)
        ]
        if len(liberty_files) <= 0 or missing_liberty_files:
            workspace.logger.error(
                "STA liberty does not exist for %s: %s; missing: %s",
                corner_name,
                liberty_files,
                missing_liberty_files,
            )
            sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
            return False

        report_dir = sta_artifact_directory(
            step.report.dir or "",
            corner_name,
            temperature,
            rcx_corner_name,
        )
        feature_dir = sta_artifact_directory(
            step.feature.dir or "",
            corner_name,
            temperature,
            rcx_corner_name,
        )
        if report_dir is None or feature_dir is None:
            workspace.logger.error(
                "STA report or feature directory is not configured for %s/%s",
                corner_name,
                rcx_corner_name,
            )
            sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Imcomplete)
            return False

        corner = f"{report_dir.parent.name}/{report_dir.name}"
        sdc_path = step_tcl_path(
            workspace,
            step,
            corner=corner_name,
            rc=rcx_corner_name,
        )
        assert sdc_path is not None  # The source constraint was validated above.

        replay_context = {
            "corner": corner,
            "rc_corner": rcx_corner_name,
            "temperature_c": temperature,
        }
        execute_corner(
            replay_context,
            config=sta_config,
            work_dir=(step.data.steps or {}).get(StepEnum.STA.value, ""),
            report_dir=report_dir,
            feature_dir=feature_dir,
            lib_paths=liberty_files,
            min_lib_paths=min_liberty_files,
            sdc_path=sdc_path,
            spef_path=spef_file,
            output_modes=("report", "structured"),
            output_sdf=True,
            max_paths=workspace.parameters.data.get("sta_max_paths", 1000),
            corner=corner,
        )

        workspace.logger.info(
            "STA artifacts for %s/%s at %sC saved to report=%s feature=%s",
            corner_name,
            rcx_corner_name,
            temperature,
            report_dir,
            feature_dir,
        )

    sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Success)

    result = save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
    )
    return finalize_save_stage(
        sub_flow,
        saved=result,
        on_saved=lambda: run_analysis(workspace=workspace, step=step, subflow=sub_flow),
    )
