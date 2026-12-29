"""Resolve explicit public inputs into per-step PlaceOpt configuration and receipts."""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from chipcompiler.data.config_params.placeopt_governance import (
    LEGACY_PARAM_GOVERNANCE,
    classify_parameter,
    validate_placeopt_explicit_parameters,
)
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.step_parameters import step_values
from chipcompiler.data.types import StepEnum, ToolName
from chipcompiler.data.workspace.config_overrides import merge_config_patch
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.utility.json import json_read_strict, json_write
from chipcompiler.utility.path import require_path
from chipcompiler.utility.threads import thread_budget

from .scenarios import optimization_baseline

STEP_CONFIG_FILE = "placement.json"
OPTIMIZATION_CONFIG_FILE = "optimization.json"
_PREFIXES = ("place.", "legalization.", "timing_opt.")
_PLACEMENT = ToolName.PLACEOPT.value
_OPTIMIZATION = "optimization"

# Internal solver keys that ecc-placeopt's flow_config.cpp owns via its active
# profile (e.g. INFLATION_S5B1_DEFAULTS). Emitting untouched legacy template
# values marks them explicit in PlaceOpt and causes profile-consistency errors.
_PROFILE_GOVERNED_UNTOUCHED_KEYS = frozenset(
    {
        "sizing_parameterization",
        "timing_surrogate_mode",
        "placement_sizing_mode",
        "real_size_execution_mode",
        "real_size_warmup_steps",
        "buffering_mode",
        "buffering_candidate_strategy",
        "buffering_segment_strategy",
        "buffering_segment_count_z_init",
        "buffering_segment_count_timing_backend",
        "buffering_segment_transfer_backend",
        "buffering_segment_live_geometry",
        "buffering_segment_integer_projection_interval",
        "buffering_segment_integer_projection_start_step",
        "buffering_segment_integer_projection_project_bsu",
        "buffering_discrete_count_proximal_lambda",
        "buffering_continuous_relaxed_optimization",
        "buffering_segment_count_tns_gradient",
        "relaxed_buffer_timing_integration_mode",
        "joint_segment_virtual_density_enabled",
        "l_direction_use_gpugr",
        "enhanced_inflation_replay_best_round_flag",
    }
)


def step_config_path(workspace: Workspace, step: WorkspaceStep) -> Path:
    return require_path(step.directory, "PlaceOpt step directory") / "config" / STEP_CONFIG_FILE


def step_optimization_config_path(workspace: Workspace, step: WorkspaceStep) -> Path:
    return step_config_path(workspace, step).with_name(OPTIMIZATION_CONFIG_FILE)


def effective_config_path(workspace: Workspace, step: WorkspaceStep) -> Path | None:
    if step.directory is not None:
        path = step_config_path(workspace, step)
        if path.is_file():
            return path
    return workspace.config.get(_PLACEMENT)


def _config_patches(data: dict) -> dict[str, dict]:
    patches: dict[str, dict] = {_PLACEMENT: {}, _OPTIMIZATION: {}}
    for key in patches:
        if isinstance(data.get(key), dict):
            merge_config_patch(patches[key], deepcopy(data[key]))
    for key, patch in data.get("config_overrides", {}).items():
        name = key.casefold().removesuffix(".json")
        if name == "placement":
            name = _PLACEMENT
        if name in patches:
            merge_config_patch(patches[name], deepcopy(patch))
    return patches


def _explicit(data: dict, patches: dict[str, dict]) -> dict[str, Any]:
    """Map config patches back to public names. Never classify the inherited baseline."""
    explicit: dict[str, Any] = {f"place.{k}": v for k, v in patches[_PLACEMENT].items()}
    for param in LEGACY_PARAM_GOVERNANCE:
        schema = lookup_schema(param)
        if schema is None or schema.config_target is None:
            continue
        target = schema.config_target
        value: Any = patches.get(target.config_key)
        for part in target.json_path:
            if not isinstance(value, dict) or part not in value:
                break
            value = value[part]
        else:
            explicit[param] = value
    for prefix in _PREFIXES:
        group = data.get(prefix[:-1])
        if isinstance(group, dict):
            explicit.update({prefix + key: value for key, value in group.items()})
    explicit.update({k: v for k, v in data.items() if k.startswith(_PREFIXES)})
    return explicit


def _resolve(
    base: dict, optimization: dict, data: dict, step_name: str, pdk_name: str | None
) -> tuple[dict, dict]:
    patches = _config_patches(data)
    explicit = _explicit(data, patches)
    scoped = step_values(data)
    errors = validate_placeopt_explicit_parameters(explicit)
    for record in data.get("workspace_param_overrides", []):
        if isinstance(record, dict) and isinstance(record.get("key"), str):
            key = record["key"]
            if key not in explicit:
                errors.extend(validate_placeopt_explicit_parameters({key: record.get("value")}))
    for name, values in scoped.items():
        params = {k: v for k, v in values.items() if k.startswith(_PREFIXES)}
        errors.extend(f"{name}: {error}" for error in validate_placeopt_explicit_parameters(params))
    if errors:
        raise ValueError("Remove or replace unsupported PlaceOpt parameters: " + "; ".join(errors))

    placement = deepcopy(base)
    configs = {_PLACEMENT: placement, _OPTIMIZATION: optimization}
    for param in LEGACY_PARAM_GOVERNANCE:
        schema = lookup_schema(param)
        if schema and schema.step_default and schema.applies_to(step_name):
            target = schema.config_target
            if target and target.config_key == _PLACEMENT and len(target.json_path) == 1:
                placement[target.json_path[0]] = deepcopy(schema.default_for(pdk_name))
    for key, patch in patches.items():
        merge_config_patch(configs[key], patch)
    values = explicit | scoped.get(step_name, {})
    for param, value in values.items():
        schema = lookup_schema(param)
        if schema is None:
            continue
        for target in schema.config_targets:
            if target.config_key not in configs:
                continue
            node = configs[target.config_key]
            for part in target.json_path[:-1]:
                node = node.setdefault(part, {})
            node[target.json_path[-1]] = deepcopy(target.render(value))
    if "place.openroad_vt_suffixes" in values and "timing_opt.vt_suffixes" not in values:
        optimization["vt_suffixes"] = deepcopy(values["place.openroad_vt_suffixes"])
    explicit_keys = set(values)
    for key in list(placement):
        param = f"place.{key}"
        if param in explicit_keys:
            continue
        gov = classify_parameter(param)
        if key in _PROFILE_GOVERNED_UNTOUCHED_KEYS or (
            gov is not None
            and gov.governance_class in {"unsupported", "legacy_only", "profile_only"}
        ):
            placement.pop(key, None)
    if str(placement.get("timing_surrogate_mode", "")).strip().lower() == "auto":
        placement["timing_surrogate_mode"] = "lut_only"
    return placement, optimization


def resolve_placement_parameters(
    base_params: dict, parameter_data: dict, pdk_name: str | None = None
) -> dict:
    return _resolve(base_params, {}, parameter_data, StepEnum.PLACEMENT.value, pdk_name)[0]


def validate_workspace_placement_parameters(workspace: Workspace) -> dict:
    return resolve_placement_parameters(
        json_read_strict(workspace.config[_PLACEMENT]),
        workspace.parameters.data,
        workspace.pdk.name,
    )


def _write(path: Path, data: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not json_write(path, data):
        raise OSError(f"Could not publish PlaceOpt configuration at {path}")
    return path


def write_step_config(workspace: Workspace, step: WorkspaceStep) -> Path:
    data = workspace.parameters.data
    placement, optimization = _resolve(
        json_read_strict(workspace.config[_PLACEMENT]),
        optimization_baseline(workspace),
        data,
        step.name,
        workspace.pdk.name,
    )
    routing_path = workspace.config.get(StepEnum.ROUTING.value)
    routing = json_read_strict(routing_path) if routing_path and routing_path.is_file() else {}
    merge_config_patch(routing, data.get("config_overrides", {}).get("routing", {}))
    for side in ("bottom", "top"):
        field = f"{side}_layer"
        layer = routing.get("RT", {}).get(f"-{side}_routing_layer")
        layer = data.get(f"route.{field}", data.get("route", {}).get(field, layer))
        if layer:
            placement[f"gpugr_{side}_routing_layer"] = layer
    placement.update(
        num_threads=thread_budget(default=int(placement.get("num_threads", 8))),
        def_input=str(step.input.def_ or ""),
        verilog_input=str(step.input.verilog or ""),
        base_design_name=workspace.design.name,
        lef_input=placement.get("lef_input")
        or [str(p) for p in (workspace.pdk.tech, *workspace.pdk.lefs) if p],
    )
    if optimization.get("vt_suffixes"):
        placement["openroad_vt_suffixes"] = optimization["vt_suffixes"]
    _write(step_optimization_config_path(workspace, step), optimization)
    return _write(step_config_path(workspace, step), placement)


def analysis_path(step: WorkspaceStep, filename: str) -> Path:
    return require_path(step.directory, "PlaceOpt step directory") / "analysis" / filename


def write_effective_config(step: WorkspaceStep, payload: Mapping[str, Any]) -> Path:
    return _write(analysis_path(step, "effective-config.json"), {**payload, "step": step.name})


def write_parameter_consumption(
    step: WorkspaceStep,
    *,
    attempt_id: str,
    params_sha256: str,
    records: Sequence[Mapping[str, Any]],
    source_version: str,
) -> Path:
    return _write(
        analysis_path(step, "parameter-consumption.v1.json"),
        {
            "schema_version": 1,
            "step": step.name,
            "tool": _PLACEMENT,
            "attempt_id": attempt_id,
            "params_sha256": params_sha256,
            "source": "placeopt.effective_config",
            "source_version": source_version,
            "records": list(records),
        },
    )
