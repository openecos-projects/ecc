"""CLI flag assembly and native DreamPlace config preparation for ecc-placeopt."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.data.step_parameters import step_parameter_view
from chipcompiler.data.types import StepEnum, ToolName
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.parameters import apply_dreamplace_overrides
from chipcompiler.tools.ecc.execution.constraints import step_tcl_path
from chipcompiler.utility import json_read, json_read_strict, json_write

from .corners import (
    _collect_early_libs,
    _collect_late_libs,
    _extract_captbl_fields,
    _extract_dont_use,
    _extract_route_layers,
    _finite_float,
    _positive_int,
    _read_json_optional,
)
from .paths import (
    _DR_MODE_ALIASES,
    _VALID_DR_MODES,
    _VALID_STA_BACKENDS,
    PlaceOptModeSpec,
    PlaceOptSubFlow,
    _step_workdir,
    placeopt_cmd_manifest_path,
    placeopt_dp_config_path,
    placeopt_macro_ppa_path,
    placeopt_macro_tcl_path,
    placeopt_staging_def,
    placeopt_staging_verilog,
    placeopt_telemetry_path,
    resolve_step_mode,
)


def _normalize_native_dreamplace_dict(
    raw: Mapping[str, Any],
    spec: PlaceOptModeSpec,
) -> dict[str, Any]:
    """Normalize a workspace DreamPlace JSON baseline for native ``ecc-placeopt`` loading.

    Raw ``ecc`` defaults (e.g. ``dreamplace_ecc.json``) carry legacy Python-resolver
    sentinels (``timing_surrogate_mode="auto"``, ``sizing_parameterization="logits"``,
    ``buffering_candidate_strategy="continuous"``, ``joint_segment_virtual_density_enabled=0``)
    that native ``config_loader`` / ``flow_config`` reject when marked explicit.
    """
    params = dict(raw)

    # Always resolve unsupported "auto" sentinel for timing_surrogate_mode.
    surrogate = str(params.get("timing_surrogate_mode", "") or "").strip().lower()
    if surrogate in {"", "auto"}:
        params["timing_surrogate_mode"] = "lut_only"

    if spec.mode in {"unified_flow", "place_opt_unified", "placement"}:
        params.setdefault("flow_kind", "placement")
        timing_opt_on = params.get("timing_opt_enabled", 0)
        if str(timing_opt_on).strip().lower() not in {"0", "false", "off", "no", ""}:
            if str(params.get("sizing_parameterization", "logits")).strip().lower() == "logits":
                params["sizing_parameterization"] = "real_size"
            if (
                str(params.get("buffering_candidate_strategy", "continuous")).strip().lower()
                == "continuous"
            ):
                params["buffering_candidate_strategy"] = "discrete_net_gradient"
            if not params.get("joint_segment_virtual_density_enabled"):
                params["joint_segment_virtual_density_enabled"] = 1
    elif spec.mode == "diff_sizing":
        params["flow_kind"] = "sizing"
        params["placement_sizing_mode"] = "size_only"
        params["sizing_parameterization"] = "real_size"
        params["timing_opt_enabled"] = 0
        params["with_sta"] = 1
        params["timing_action_gradient_mode"] = "lut_action"
        params["diff_sizing_continuous_steps"] = 0
        if params.get("diff_sizing_optimization_flows") is None:
            params["diff_sizing_optimization_flows"] = [
                ["quad", 50, {"wns": 500.0, "tns": 5.0, "cap": 1.0, "slew": 1.0}, 1.0]
            ]
    elif spec.mode == "diff_opt":
        params["flow_kind"] = "placement"
        params["with_sta"] = 1
        if str(params.get("sizing_parameterization", "logits")).strip().lower() == "logits":
            params["sizing_parameterization"] = "real_size"
        if (
            str(params.get("buffering_candidate_strategy", "continuous")).strip().lower()
            == "continuous"
        ):
            params["buffering_candidate_strategy"] = "discrete_net_gradient"
        if not params.get("joint_segment_virtual_density_enabled"):
            params["joint_segment_virtual_density_enabled"] = 1
    elif spec.mode in {"macro_placement", "legalization"}:
        params["with_sta"] = 0
        params["timing_opt_enabled"] = 0
        params["diff_timing_driven_placement"] = 0
        params["differentiable_timing_obj"] = 0
        params["timing_eval_flag"] = 0
        params["timing_placement_carrier"] = "direct_loss"

    return params


def _workspace_parameter_data(workspace: Workspace) -> dict[str, Any]:
    params_obj = getattr(workspace, "parameters", None)
    if params_obj is None:
        return {}
    param_path = getattr(params_obj, "path", None)
    if param_path and Path(param_path).is_file():
        if str(param_path).endswith(".toml"):
            from chipcompiler.data.parameter import load_parameter

            loaded = load_parameter(Path(param_path)).data
            return dict(loaded) if isinstance(loaded, Mapping) else {}
        loaded = json_read(Path(param_path))
        return dict(loaded) if isinstance(loaded, Mapping) else {}
    data = getattr(params_obj, "data", None)
    return dict(data) if isinstance(data, Mapping) else {}


def _populate_native_design_inputs(
    workspace: Workspace,
    step: EccStep,
    params: dict[str, Any],
) -> None:
    """Populate ``design_inputs`` required by native ``diff_sizing`` / ``diff_opt`` STA."""
    sizer_cfg = _read_json_optional(workspace.config.get("sizer"))
    existing = params.get("design_inputs")
    design_inputs: dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}

    tech_lef = getattr(workspace.pdk, "tech", None)
    lefs = list(getattr(workspace.pdk, "lefs", None) or [])
    libs = _collect_late_libs(workspace, sizer_cfg)
    sdc_path = step_tcl_path(workspace, step)
    sta_config = workspace.config.get(StepEnum.STA.value)

    if tech_lef:
        design_inputs.setdefault("tech_lef_path", str(tech_lef))
    if lefs:
        design_inputs.setdefault("lef_paths", [str(path) for path in lefs])
    if libs:
        design_inputs["lib_paths"] = [str(path) for path in libs]
    if sdc_path is not None:
        design_inputs["sdc_path"] = str(sdc_path)
    if sta_config:
        design_inputs.setdefault("sta_config", str(sta_config))
    design_inputs.setdefault("work_dir", str(_step_workdir(step) / "native_sta"))
    design_inputs.setdefault("timing_mode", "model_only")
    params["design_inputs"] = design_inputs


def prepare_native_dreamplace_config(
    workspace: Workspace,
    step: EccStep,
    spec: PlaceOptModeSpec,
) -> Path | None:
    """Write a native-compatible step DreamPlace JSON under ``<step>/script/``."""
    raw_path = workspace.config.get("dreamplace")
    if not raw_path:
        return None
    raw_data = json_read_strict(Path(raw_path))
    if not isinstance(raw_data, Mapping):
        raise ValueError(
            f"ecc-placeopt dreamplace config {raw_path} must be a JSON object, "
            f"got {type(raw_data).__name__}"
        )
    merged: dict[str, Any] = dict(raw_data)
    param_data = _workspace_parameter_data(workspace)
    if param_data:
        view = step_parameter_view(param_data, step.name)
        merged = apply_dreamplace_overrides(merged, view)
    normalized = _normalize_native_dreamplace_dict(merged, spec)
    if spec.mode in {"diff_sizing", "diff_opt"}:
        _populate_native_design_inputs(workspace, step, normalized)
    out_path = placeopt_dp_config_path(step)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not json_write(file_path=out_path, data=normalized):
        raise OSError(f"Failed to write native ecc-placeopt config: {out_path}")
    return out_path


def build_placeopt_argv(
    workspace: Workspace,
    step: EccStep,
    *,
    input_def: Path | None = None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    telemetry_json: Path | None = None,
    explicit_mode: str | None = None,
    mode_spec: PlaceOptModeSpec | None = None,
    dr_mode: str | None = None,
    sta_backend: str | None = None,
    sta_threads: int | None = None,
    rt_threads: int | None = None,
    checkpoint_dir: Path | None = None,
) -> list[str]:
    """Assemble the exact CLI argument list (excluding executable) for ``ecc-placeopt``."""
    sizer_path = workspace.config.get("sizer")
    sizer_cfg = _read_json_optional(sizer_path)
    placeopt_cfg = sizer_cfg.get("placeopt", {})
    if not isinstance(placeopt_cfg, Mapping):
        placeopt_cfg = {}

    spec = (
        mode_spec
        if mode_spec is not None
        else resolve_step_mode(workspace, step, explicit_mode=explicit_mode)
    )

    argv: list[str] = ["--mode", spec.mode]
    if spec.resume_from:
        argv.extend(["--resume-from", spec.resume_from])
    if spec.stop_after:
        argv.extend(["--stop-after", spec.stop_after])

    has_dp_config = False
    if spec.needs_dp_config and workspace.config.get("dreamplace"):
        native_dp_cfg = prepare_native_dreamplace_config(workspace, step, spec)
        if native_dp_cfg is not None:
            argv.extend(["--config", str(native_dp_cfg)])
            has_dp_config = True

    db_cfg = workspace.config.get("db")
    if db_cfg:
        argv.extend(["--db-config", str(db_cfg)])

    if spec.needs_sizer_config and sizer_path:
        argv.extend(["--sizer-config", str(sizer_path)])

    cts_cfg = workspace.config.get(StepEnum.CTS.value)
    if spec.needs_cts_config and cts_cfg:
        argv.extend(["--cts-config", str(cts_cfg)])

    rt_cfg = workspace.config.get(StepEnum.ROUTING.value)
    if spec.needs_rt_config and rt_cfg:
        argv.extend(["--rt-config", str(rt_cfg)])

    resolved_in_def = input_def or step.input.def_
    if resolved_in_def:
        argv.extend(["--def", str(resolved_in_def)])

    design_name = workspace.design.top_module or workspace.design.name
    argv.extend(["--design", str(design_name)])
    argv.extend(["--result-dir", str(_step_workdir(step))])

    if spec.needs_sta:
        backend = (sta_backend or str(placeopt_cfg.get("sta_backend", "opensta"))).strip().lower()
        if backend not in _VALID_STA_BACKENDS:
            raise ValueError(
                f"invalid ecc-placeopt sta_backend {backend!r}; expected one of "
                f"{sorted(_VALID_STA_BACKENDS)}"
            )
        argv.extend(["--sta-backend", backend])

        resolved_sta_threads = sta_threads or _positive_int(
            placeopt_cfg.get("sta_threads"), field_name="sta_threads"
        )
        if resolved_sta_threads is not None:
            argv.extend(["--sta-threads", str(resolved_sta_threads)])

        resolved_rt_threads = rt_threads or _positive_int(
            placeopt_cfg.get("rt_threads"), field_name="rt_threads"
        )
        if resolved_rt_threads is not None:
            argv.extend(["--rt-threads", str(resolved_rt_threads)])

        sdc_path = step_tcl_path(workspace, step)
        if sdc_path is not None:
            argv.extend(["--sdc", str(sdc_path)])

        for lib in _collect_late_libs(workspace, sizer_cfg):
            argv.extend(["--lib", str(lib)])
        for min_lib in _collect_early_libs(workspace, sizer_cfg):
            argv.extend(["--min-lib", str(min_lib)])

        late_captbl, early_res_captbl, early_captbl, late_temp, early_temp = _extract_captbl_fields(
            workspace, sizer_cfg
        )
        if late_captbl is not None:
            argv.extend(["--captbl", str(late_captbl)])
        if early_res_captbl is not None:
            argv.extend(["--early-res-captbl", str(early_res_captbl)])
        if early_captbl is not None:
            argv.extend(["--early-captbl", str(early_captbl)])
        if late_temp is not None:
            argv.extend(["--late-temp-c", f"{late_temp:g}"])
        if early_temp is not None:
            argv.extend(["--early-temp-c", f"{early_temp:g}"])

        min_layer, max_layer = _extract_route_layers(workspace, sizer_cfg)
        if min_layer:
            argv.extend(["--min-route-layer", min_layer])
        if max_layer:
            argv.extend(["--max-route-layer", max_layer])

        hold_stage = sizer_cfg.get("hold_stage")
        hold_stage_margin = (
            hold_stage.get("hold_margin") if isinstance(hold_stage, Mapping) else None
        )
        raw_hold_margin = (
            hold_stage_margin
            if hold_stage_margin is not None
            else sizer_cfg.get("hold_margin", placeopt_cfg.get("hold_margin"))
        )
        hold_margin = _finite_float(raw_hold_margin, field_name="hold_margin")
        if hold_margin is not None:
            argv.extend(["--hold-margin", f"{hold_margin:g}"])

        max_fanout = _positive_int(sizer_cfg.get("max_fanout"), field_name="max_fanout")
        if max_fanout is not None:
            argv.extend(["--max-fanout", str(max_fanout)])

        max_util = _finite_float(sizer_cfg.get("max_utilization"), field_name="max_utilization")
        if max_util is not None:
            if not (0.0 < max_util <= 1.0):
                raise ValueError(f"ecc-placeopt max_utilization must be in (0, 1], got {max_util}")
            argv.extend(["--max-utilization", f"{max_util:g}"])

        for pattern in _extract_dont_use(sizer_cfg):
            argv.extend(["--dont-use", pattern])

    if (
        spec.mode in {"unified_flow", "place_opt_unified"}
        and has_dp_config
        and spec.resume_from is None
        and spec.stop_after != "preplace"
    ):
        resolved_backend = (
            (sta_backend or str(placeopt_cfg.get("sta_backend", "opensta"))).strip().lower()
        )
        if resolved_backend == "opensta":
            phase2_engine = str(placeopt_cfg.get("phase2_engine", "physyn")).strip().lower()
            if phase2_engine and phase2_engine != "legacy":
                argv.extend(["--phase2-engine", phase2_engine])
                phase2_max_cones = _positive_int(
                    placeopt_cfg.get("phase2_max_cones", 10),
                    field_name="phase2_max_cones",
                )
                if phase2_max_cones is not None:
                    argv.extend(["--phase2-max-cones", str(phase2_max_cones)])
        two_tier_hfn = placeopt_cfg.get("enable_two_tier_hfn", True)
        argv.extend(["--enable-two-tier-hfn", "1" if two_tier_hfn else "0"])
        cone_opt_windows = _positive_int(
            placeopt_cfg.get("cone_opt_windows", 2),
            field_name="cone_opt_windows",
        )
        if cone_opt_windows is not None:
            argv.extend(["--cone-opt-windows", str(cone_opt_windows)])
        cone_opt_budget = _finite_float(
            placeopt_cfg.get("cone_opt_area_budget", 0.03),
            field_name="cone_opt_area_budget",
        )
        if cone_opt_budget is not None:
            argv.extend(["--cone-opt-area-budget", f"{cone_opt_budget:g}"])

    if spec.mode == "ccopt_unified":
        post_cts_opt = placeopt_cfg.get("enable_post_cts_opt", True)
        argv.extend(["--enable-post-cts-opt", "1" if post_cts_opt else "0"])

    if spec.needs_rt_config and spec.mode in {"unified_flow", "route_opt_unified"}:
        if "enable_detailed_route" in placeopt_cfg:
            enable_dr = placeopt_cfg["enable_detailed_route"]
            if isinstance(enable_dr, bool):
                argv.extend(["--enable-detailed-route", "1" if enable_dr else "0"])
            elif isinstance(enable_dr, int) and enable_dr in (0, 1):
                argv.extend(["--enable-detailed-route", str(enable_dr)])
            else:
                raise ValueError(
                    f"invalid ecc-placeopt enable_detailed_route {enable_dr!r}; "
                    "expected bool or 0/1"
                )
        elif spec.mode == "route_opt_unified" and spec.stop_after != "post_gr":
            argv.extend(["--enable-detailed-route", "1"])

        default_dr_mode = (
            "resident"
            if spec.mode == "route_opt_unified" and spec.stop_after != "post_gr"
            else None
        )
        resolved_dr_mode = dr_mode or (
            str(placeopt_cfg["dr_mode"]).strip().lower()
            if placeopt_cfg.get("dr_mode")
            else default_dr_mode
        )
        if resolved_dr_mode is not None:
            resolved_dr_mode = _DR_MODE_ALIASES.get(resolved_dr_mode, resolved_dr_mode)
            if resolved_dr_mode not in _VALID_DR_MODES:
                raise ValueError(
                    f"invalid ecc-placeopt dr_mode {resolved_dr_mode!r}; expected one of "
                    f"{sorted(_VALID_DR_MODES)}"
                )
            argv.extend(["--dr-mode", resolved_dr_mode])

    if checkpoint_dir is not None:
        argv.extend(["--checkpoint-dir", str(checkpoint_dir)])

    resolved_out_def = output_def or placeopt_staging_def(step)
    argv.extend(["--output-def", str(resolved_out_def)])

    if spec.writes_verilog:
        resolved_out_v = output_verilog or placeopt_staging_verilog(step)
        argv.extend(["--output-verilog", str(resolved_out_v)])

    if spec.mode == "macro_placement":
        argv.extend(["--macro-tcl", str(placeopt_macro_tcl_path(step))])
        argv.extend(["--ppa", str(placeopt_macro_ppa_path(step))])

    resolved_tel = telemetry_json or placeopt_telemetry_path(step)
    argv.extend(["--telemetry-json", str(resolved_tel)])
    return argv


def build_step_config(workspace: Workspace, step: EccStep) -> None:
    """Persist the deterministic ``ecc-placeopt`` invocation manifest and subflow."""
    manifest_path = placeopt_cmd_manifest_path(step)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    spec = resolve_step_mode(workspace, step)
    argv = build_placeopt_argv(workspace, step, mode_spec=spec)
    payload = {
        "schema_version": 1,
        "step_name": step.name,
        "tool": ToolName.PLACEOPT.value,
        "mode": spec.mode,
        "resume_from": spec.resume_from,
        "stop_after": spec.stop_after,
        "writes_verilog": spec.writes_verilog,
        "argv": argv,
        "staging_def": str(placeopt_staging_def(step)),
        "staging_verilog": str(placeopt_staging_verilog(step)) if spec.writes_verilog else None,
        "telemetry_json": str(placeopt_telemetry_path(step)),
    }
    json_write(file_path=manifest_path, data=payload)

    subflow = PlaceOptSubFlow(workspace=workspace, workspace_step=step)
    subflow.build_sub_flow()

    from .checklist import PlaceOptChecklist

    PlaceOptChecklist(workspace=workspace, workspace_step=step)
