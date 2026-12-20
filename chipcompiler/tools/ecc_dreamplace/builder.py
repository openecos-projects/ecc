#!/usr/bin/env python

import math
import os
from copy import deepcopy
from pathlib import Path

from chipcompiler.data import (
    EccStep,
    SkippableStepEnum,
    StepEnum,
    Workspace,
    WorkspaceStep,
    build_workspace_config_paths,
)
from chipcompiler.data.flow.controls import skip_display_plots_requested
from chipcompiler.data.step_parameters import step_parameter_view
from chipcompiler.tools.ecc import builder as ecc_builder
from chipcompiler.tools.ecc_dreamplace.parameter_overrides import (
    apply_direct_config_overrides,
)
from chipcompiler.tools.ecc_dreamplace.parameter_overrides import (
    apply_parameter_overrides as _apply_parameter_overrides,
)
from chipcompiler.utility import json_read, json_write
from chipcompiler.utility.path import require_path

from .diff_opt import apply_diff_opt_defaults
from .diff_opt import prepare_drive_table as prepare_diff_opt_drive_table
from .run_modes import force_mode_config, step_geometry_mode
from .timing_coefficients import resolve_timing_coefficients


def apply_parameter_overrides(
    base_params: dict,
    parameter_data: dict,
) -> dict:
    """Apply DreamPlace overrides onto a DreamPlace config dictionary.

    Kept as a compatibility entrypoint for external benchmark integrations.
    """
    return _apply_parameter_overrides(base_params, parameter_data)


def _current_parameter_data(workspace: Workspace) -> dict:
    parameter_path = workspace.parameters.path
    if parameter_path and os.path.exists(parameter_path):
        if str(parameter_path).endswith(".toml"):
            from chipcompiler.data.parameter import load_parameter

            return load_parameter(Path(parameter_path)).data
        return json_read(parameter_path)

    return workspace.parameters.data


def _set_step_fields(params: dict, step: WorkspaceStep) -> dict:
    params["def_input"] = str(step.input.def_ or "")
    params["verilog_input"] = str(step.input.verilog or "")
    params["result_dir"] = str(step.data.workdir_for(step.name))
    return params


def _apply_placement_buffering_profile(
    params: dict,
) -> tuple[dict, set[str]]:
    """Expand the small placement buffering mode into internal lane settings."""

    if not bool(params.get("timing_opt_enabled", 1)) or params.get("buffering_mode") != "candidate":
        return params, set()
    drive_type_mode = params.get("buffering_candidate_drive_type_mode") or "fast_buffers"
    candidate_policy = params.get("buffering_candidate_policy") or "rebuffer_sites"
    buffering_rounds = int(params.get("timing_opt_buffering_rounds", 3))
    params = params | {
        "buffering_segment_strategy": "continuous",
        "buffering_candidate_strategy": "discrete_net_gradient",
        "buffering_candidate_policy": candidate_policy,
        "buffering_candidate_drive_type_mode": drive_type_mode,
        "timing_opt_buffering_rounds": buffering_rounds,
        "buffering_fixed_buffer_master": "",
        "buffering_fixed_bsu_index": None,
    }
    internal_keys = {
        "buffering_segment_strategy",
        "buffering_candidate_strategy",
        "buffering_candidate_policy",
        "buffering_candidate_drive_type_mode",
        "timing_opt_buffering_rounds",
        "buffering_fixed_buffer_master",
        "buffering_fixed_bsu_index",
    }
    return params, internal_keys


STEP_CONFIG_FILE = "dreamplace_ecc.json"


def step_config_path(workspace: Workspace, step: WorkspaceStep) -> Path:
    """The step's own DreamPlace config, ``<step dir>/config/dreamplace_ecc.json``.

    The workspace ``config/dreamplace_ecc.json`` is the baseline every step
    starts from; each DreamPlace step (and an owner of inner legalization)
    resolves its effective config into its own step directory, so no step
    rewrites another's inputs.
    """
    _ = workspace
    return require_path(step.directory, "DreamPlace step directory") / "config" / STEP_CONFIG_FILE


def effective_config_path(workspace: Workspace, step: WorkspaceStep) -> Path | None:
    """The step's config once it is built, else the workspace baseline."""
    if step.directory is not None:
        path = step_config_path(workspace, step)
        if path.is_file():
            return path
    baseline = workspace.config.get("dreamplace") if workspace.config else None
    return Path(baseline) if baseline else None


def _resolve_diff_sizing_rc_mode(result: dict, explicit_keys) -> str:
    explicit = set(explicit_keys or ())
    if "diff_sizing_timing_rc_mode" in explicit:
        mode = result.get("diff_sizing_timing_rc_mode", "gr")
    elif "timing_rc_mode" in explicit:
        mode = result.get("timing_rc_mode", "gr")
    elif "diff_sizing_timing_rc_mode" in result:
        mode = result.get("diff_sizing_timing_rc_mode")
    elif "timing_rc_mode" in result:
        mode = result.get("timing_rc_mode")
    else:
        mode = "gr"
    mode = str(mode or "gr")
    if mode not in {"placement", "gr", "spef"}:
        raise ValueError("diff_sizing_timing_rc_mode must be one of: placement, gr, spef")
    return mode


def _apply_workspace_dreamplace_overrides(
    base_params: dict, workspace: Workspace, *, step_name: str | None = None
) -> tuple[dict, dict, set[str]]:
    parameter_data = _current_parameter_data(workspace)
    if step_name is not None:
        parameter_data = step_parameter_view(parameter_data, step_name)
    params, explicit_keys = _dreamplace_overrides(base_params, parameter_data)
    return params, parameter_data, explicit_keys


def _dreamplace_overrides(base_params: dict, parameter_data: dict) -> tuple[dict, set[str]]:
    params = apply_parameter_overrides(base_params, parameter_data)
    params = apply_direct_config_overrides(params, parameter_data)
    dreamplace_overrides = parameter_data.get("dreamplace")
    explicit_keys = set(dreamplace_overrides) if isinstance(dreamplace_overrides, dict) else set()
    explicit_keys.update(apply_direct_config_overrides({}, parameter_data))
    return params, explicit_keys


def diff_sizing_rc_mode(workspace: Workspace, step: WorkspaceStep) -> str:
    workdir = step.data.workdir_for(step.name) if step.data is not None else None
    if workdir is not None:
        generated_path = Path(workdir) / "dreamplace_diff_sizing.json"
        if generated_path.is_file():
            return _resolve_diff_sizing_rc_mode(json_read(generated_path), None)
    config_path = (workspace.config or {}).get("dreamplace")
    if not config_path and workspace.directory:
        config_path = build_workspace_config_paths(workspace)["dreamplace"]
    base_params = json_read(config_path) if config_path and os.path.isfile(config_path) else {}
    params, _, explicit_keys = _apply_workspace_dreamplace_overrides(
        base_params, workspace, step_name=step.name
    )
    return _resolve_diff_sizing_rc_mode(params, explicit_keys)


def _apply_diff_sizing_defaults(params: dict, *, explicit_keys=None) -> dict:
    """Apply standalone up-50 sizing with selectable placement/GR RC."""
    result = deepcopy(params)
    continuous_steps = result.get("diff_sizing_continuous_steps", 0)
    terminal_gr_sta_enabled = result.get("diff_sizing_terminal_gr_sta_enabled", 0)
    if terminal_gr_sta_enabled not in (0, 1, False, True):
        raise ValueError("diff_sizing_terminal_gr_sta_enabled must be 0 or 1")
    if (
        isinstance(continuous_steps, bool)
        or not isinstance(continuous_steps, int)
        or not 0 <= continuous_steps <= 1000
    ):
        raise ValueError("diff_sizing_continuous_steps must be an integer in [0, 1000]")
    action_mode = str(result.get("timing_action_gradient_mode", "lut_action") or "lut_action")
    if action_mode not in {"off", "lut_action"}:
        raise ValueError("timing_action_gradient_mode must be one of: off, lut_action")
    score_objective = str(result.get("timing_action_score_objective", "loss") or "loss")
    if score_objective not in {"loss", "tns", "wns"}:
        raise ValueError("timing_action_score_objective must be one of: loss, tns, wns")
    if action_mode == "lut_action" and continuous_steps != 0:
        raise ValueError(
            "lut_action standalone diff_sizing requires diff_sizing_continuous_steps=0"
        )
    from dreamplace.flows.config.specs import parse_diff_sizing_flows

    coefficients = resolve_timing_coefficients(result, "diff_sizing_coefficients")
    flow_config = result.get("diff_sizing_optimization_flows")
    if flow_config is None and action_mode == "lut_action":
        flow_config = [["quad", 50, coefficients, 1.0]]
    flows = parse_diff_sizing_flows(flow_config)
    if flows is not None and action_mode != "lut_action":
        raise ValueError(
            "diff_sizing_optimization_flows requires timing_action_gradient_mode=lut_action"
        )
    if flows is not None:
        result["diff_sizing_optimization_flows"] = [spec.to_list() for spec in flows]
    timing_rc_mode = _resolve_diff_sizing_rc_mode(result, explicit_keys)
    if timing_rc_mode == "spef" and bool(terminal_gr_sta_enabled):
        raise ValueError(
            "diff_sizing_terminal_gr_sta_enabled requires diff_sizing_timing_rc_mode=gr"
        )
    raw_spef_scale = result.get("spef_coupling_cap_scale", 1.0)
    if isinstance(raw_spef_scale, bool):
        raise ValueError("spef_coupling_cap_scale must be a finite nonnegative float")
    try:
        spef_coupling_cap_scale = float(1.0 if raw_spef_scale is None else raw_spef_scale)
    except (TypeError, ValueError) as exc:
        raise ValueError("spef_coupling_cap_scale must be a finite nonnegative float") from exc
    if not math.isfinite(spef_coupling_cap_scale) or spef_coupling_cap_scale < 0.0:
        raise ValueError("spef_coupling_cap_scale must be a finite nonnegative float")
    raw_spef_reconcile = result.get("spef_reconcile_lumped_cap", 0)
    if raw_spef_reconcile not in (0, 1, False, True):
        raise ValueError("spef_reconcile_lumped_cap must be 0 or 1")
    spef_reconcile_lumped_cap = int(bool(raw_spef_reconcile))
    spef_input = str(result.get("spef_input", "") or "").strip()
    result["diff_sizing_coefficients"] = coefficients
    result.update(
        flow_kind="sizing",
        place_io_engine="ecc",
        timing_rc_mode=timing_rc_mode,
        spef_input=spef_input,
        spef_coupling_cap_scale=spef_coupling_cap_scale,
        spef_reconcile_lumped_cap=spef_reconcile_lumped_cap,
        placement_sizing_mode="size_only",
        sizing_parameterization="real_size",
        real_size_execution_mode="warmup_to_discrete",
        real_size_warmup_steps=continuous_steps,
        continuous_size_dynamics_mode="none",
        target_density=0.4,
        cell_padding_sites=0,
        single_side_cell_padding_flag=0,
        detailed_place_with_padding_flag=0,
        # Match placement's adaptive bin profile.  compute_auto_bin_counts
        # keeps its 512-bin cap, and GR sizing follows the resolved placement
        # bin count when auto_adjust_bins is enabled.
        auto_adjust_bins=1,
        num_bins_x=256,
        num_bins_y=256,
        route_num_bins_x=512,
        route_num_bins_y=512,
        timing_opt_enabled=0,
        timing_opt_flag=0,
        timing_eval_flag=1,
        routability_opt_flag=0,
        l_shape_routability_flag=0,
        adjust_gpugr_area_flag=0,
        gpugr_final_eval_flag=0,
        enable_net_weighting=0,
        pin2pin_net_weighting=0,
        buffering_continuous_relaxed_optimization=False,
        buffering_segment_count_tns_gradient=False,
        buffering_segment_strategy="continuous",
        buffering_candidate_strategy="continuous",
        enable_relaxed_buffer_timing=False,
        joint_segment_virtual_density_enabled=0,
        gpu=0,
        gpugr_backend="cpu_pr_maze",
        gpugr_bottom_routing_layer=result.get("gpugr_bottom_routing_layer") or "",
        gpugr_top_routing_layer=result.get("gpugr_top_routing_layer") or "",
        gr_sizing_rrr_iters=3 if timing_rc_mode == "gr" else 0,
        enable_fillers=0,
        random_center_init_flag=0,
        legalize_flag=1,
        detailed_place_flag=0,
        detailed_place_engine="",
        diff_sizing_continuous_steps=continuous_steps,
        diff_sizing_terminal_gr_sta_enabled=int(bool(terminal_gr_sta_enabled)),
        diff_sizing_timing_rc_mode=timing_rc_mode,
        timing_wns_coeff=coefficients["wns"],
        timing_tns_coeff=coefficients["tns"],
        timing_cap_weight=coefficients["cap"],
        timing_slew_weight=coefficients["slew"],
        timing_grad_balance_weight=1.0,
        timing_grad_balance_target_ratio=0.0,
        timing_action_score_objective=score_objective,
    )
    if action_mode == "lut_action":
        result.update(
            sizing_parameterization="real_size",
            real_size_execution_mode="continuous_only",
            real_size_warmup_steps=0,
            continuous_size_dynamics_mode="none",
        )
    elif continuous_steps == 0:
        result.update(
            sizing_parameterization="logits",
            real_size_execution_mode="continuous_only",
            real_size_warmup_steps=0,
            continuous_size_dynamics_mode="discrete_gradient_topk",
        )
    stages = list(result.get("global_place_stages") or [{}])
    first_stage = dict(stages[0]) if isinstance(stages[0], dict) else {}
    stage_rounds = sum(spec.rounds for spec in flows) if flows is not None else 50
    first_stage.update(
        num_bins_x=256,
        num_bins_y=256,
        iteration=stage_rounds,
        optimizer="adam",
    )
    result["global_place_stages"] = [first_stage]
    return result


def build_step(
    workspace: Workspace,
    step_name: str,
    input_def: Path | None,
    input_verilog: Path | None,
    input_db: Path | str | None = None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    output_gds: Path | None = None,
    *,
    step_directory: Path | None = None,
    input_gds: Path | None = None,
) -> EccStep:
    step = ecc_builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=input_def,
        input_verilog=input_verilog,
        input_db=input_db,
        output_def=output_def,
        output_verilog=output_verilog,
        output_gds=output_gds,
        step_directory=step_directory,
        tool="dreamplace",
        input_gds=input_gds,
    )

    return step


def build_step_space(step: WorkspaceStep) -> None:
    ecc_builder.build_step_space(step)


def build_step_config(workspace: Workspace, step: EccStep) -> None:
    # build ecc config
    ecc_builder.build_step_config(workspace, step)

    from .checklist import DreamplaceChecklist

    DreamplaceChecklist(workspace=workspace, workspace_step=step)
    write_step_config(workspace, step)


def _apply_step_schema_defaults(base_params: dict, pdk: str | None, step_name: str) -> dict:
    from chipcompiler.data.config_params import CONFIG_PARAM_SCHEMAS

    params = deepcopy(base_params)
    for schema in CONFIG_PARAM_SCHEMAS:
        target = schema.config_target
        if (
            schema.step_default
            and target is not None
            and target.config_key == "dreamplace"
            and len(target.json_path) == 1
            and schema.applies_to(step_name)
        ):
            params[target.json_path[0]] = deepcopy(schema.default_for(pdk))
    return params


def _candidate_drive_table_required(params: dict) -> bool:
    return (
        bool(params.get("timing_opt_enabled", 1))
        and params.get("buffering_mode") == "candidate"
        and params.get("buffering_candidate_drive_type_mode") == "four_strength_table"
    )


def resolve_placement_parameters(base: dict, parameter_data: dict, pdk: str | None) -> dict:
    """Compute placement's effective parameter profile without writing step files."""
    step = StepEnum.PLACEMENT.value
    base = _apply_step_schema_defaults(base, pdk, step)
    view = step_parameter_view(parameter_data, step)
    params, explicit_keys = _dreamplace_overrides(base, view)
    params, profile_keys = _apply_placement_buffering_profile(params)
    if _candidate_drive_table_required(params):
        # The builder supplies this generated filename when it writes the step.
        # The profile resolver checks its presence without reading the table.
        params["buffering_candidate_drive_strength_table"] = "buffer_drive_strength.json"
    resolved = _resolve_profile(params, explicit_keys | profile_keys)
    return apply_direct_config_overrides(apply_parameter_overrides(resolved, view), view)


def validate_workspace_placement_parameters(workspace: Workspace) -> None:
    resolve_placement_parameters(
        json_read(workspace.config["dreamplace"]),
        workspace.parameters.data,
        workspace.pdk.name,
    )


def _resolve_profile(params: dict, explicit_keys: set[str]) -> dict:
    from dreamplace.flows.config.resolver import resolve_flow_config

    return resolve_flow_config(
        params,
        explicit_keys=explicit_keys
        | (
            {
                "buffering_fixed_buffer_master",
                "openroad_vt_suffixes",
                "buffering_candidate_drive_strength_table",
            }
            & params.keys()
        ),
    )


def write_step_config(workspace: Workspace, step: EccStep) -> Path:
    """Resolve *step*'s DreamPlace config from the workspace baseline into its step directory."""
    if not workspace.config:
        workspace.config = build_workspace_config_paths(workspace)
    raw_pdk = workspace.parameters.data.get("pdk") or getattr(workspace.pdk, "name", "")
    base_params = _apply_step_schema_defaults(
        json_read(workspace.config["dreamplace"]), str(raw_pdk or "") or None, step.name
    )
    if step.name == SkippableStepEnum.TIMING_OPT.value:
        base_params["cell_padding_sites"] = 0
    # The step's own values replay as part of its direct config patch.
    params, parameter_data, explicit_keys = _apply_workspace_dreamplace_overrides(
        base_params, workspace, step_name=step.name
    )
    if step.name == StepEnum.PLACEMENT.value:
        params, profile_keys = _apply_placement_buffering_profile(params)
        explicit_keys.update(profile_keys)
        if _candidate_drive_table_required(params):
            params = prepare_diff_opt_drive_table(workspace, step, params)
    if step.name == SkippableStepEnum.DIFF_OPT.value:
        params = prepare_diff_opt_drive_table(workspace, step, apply_diff_opt_defaults(params))
    elif step.name == StepEnum.DIFF_SIZING.value:
        params = _apply_diff_sizing_defaults(params, explicit_keys=explicit_keys)

    params = _resolve_profile(params, explicit_keys)
    # Canonical profiles own defaults; explicit workspace values own the final
    # effective config and therefore must be replayed after profile expansion.
    params = apply_parameter_overrides(params, parameter_data)
    params = apply_direct_config_overrides(params, parameter_data)
    if step.name == SkippableStepEnum.DIFF_OPT.value:
        params = prepare_diff_opt_drive_table(workspace, step, apply_diff_opt_defaults(params))
    elif step.name == StepEnum.DIFF_SIZING.value:
        # Workspace-level placement values (density, padding and routability)
        # are intentionally not shared with the standalone sizing lane.
        params = _apply_diff_sizing_defaults(params, explicit_keys=explicit_keys)
    mode = step_geometry_mode(step.name)
    if mode is not None:
        params = force_mode_config(params, mode)
    if "plot_flag" not in explicit_keys and skip_display_plots_requested(workspace):
        params["plot_flag"] = 0
    params = _set_step_fields(params, step)

    config_path = step_config_path(workspace, step)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if not json_write(config_path, params):
        raise OSError(f"Failed to write DreamPlace step config: {config_path}")
    return config_path
