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
STEP_CTS_CONFIG_FILE = "cts.json"
STEP_ROUTING_CONFIG_FILE = "routing.json"
OPTIMIZATION_CONFIG_FILE = "optimization.json"
_PREFIXES = ("place.", "legalization.", "timing_opt.")
_PLACEMENT = ToolName.PLACEOPT.value
_OPTIMIZATION = "optimization"
_INT32_MAX = 2_147_483_647  # Native routing parses -thread_number with std::stoi.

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


def step_cts_config_path(workspace: Workspace, step: WorkspaceStep) -> Path:
    return step_config_path(workspace, step).with_name(STEP_CTS_CONFIG_FILE)


def step_routing_config_path(workspace: Workspace, step: WorkspaceStep) -> Path:
    return step_config_path(workspace, step).with_name(STEP_ROUTING_CONFIG_FILE)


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
) -> tuple[dict, dict, set[str]]:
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
        if param in ("place.openroad_vt_suffixes", "timing_opt.vt_suffixes"):
            if (
                not isinstance(value, Sequence)
                or isinstance(value, (str, bytes))
                or not value
                or any(not isinstance(suffix, str) or not suffix.strip() for suffix in value)
            ):
                raise ValueError("openroad_vt_suffixes must contain at least one non-empty suffix")
            value = [suffix.strip() for suffix in value]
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
        optimization["vt_suffixes"] = placement["openroad_vt_suffixes"]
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
    if not placement.get("openroad_vt_suffixes"):
        placement.pop("openroad_vt_suffixes", None)
    return placement, optimization, explicit_keys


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


def validate_rt_thread_number(raw: object) -> int | None:
    if raw is None:
        return None
    count = raw
    if isinstance(raw, str):
        digits = raw.strip().removeprefix("+")
        if digits.isascii() and digits.isdecimal():
            count = int(digits)
    if isinstance(count, int) and not isinstance(count, bool) and 1 <= count <= _INT32_MAX:
        return count
    raise ValueError(
        f"Invalid routing RT.-thread_number: {raw!r}; expected a positive integer <= {_INT32_MAX}"
    )


def _read_patched_config(path: Path, patch: dict | None, label: str) -> dict:
    config = deepcopy(json_read_strict(path))
    if not isinstance(config, dict):
        raise ValueError(f"{label} config must be an object: {path}")
    if patch is not None:
        merge_config_patch(config, deepcopy(patch))
    return config


def read_cts_config(path: Path, patch: dict | None = None) -> dict:
    return _read_patched_config(path, patch, "CTS")


def read_routing_config(path: Path, patch: dict | None = None) -> dict:
    routing = _read_patched_config(path, patch, "Routing")
    if not isinstance(routing.setdefault("RT", {}), dict):
        raise ValueError(f"Routing RT must be an object: {path}")
    return routing


def _apply_routing_layers(data: dict, placement: dict, explicit_keys: set[str], rt: dict) -> None:
    overrides = data.get("config_overrides", {}).get("routing", {}).get("RT", {})
    for side in ("bottom", "top"):
        field = f"{side}_layer"
        route_key = f"route.{field}"
        rt_key = f"-{side}_routing_layer"
        place_field = f"gpugr_{side}_routing_layer"
        place_key = f"place.{place_field}"
        route_val = data.get(route_key, data.get("route", {}).get(field, overrides.get(rt_key)))
        if place_key in explicit_keys:
            place_val = placement[place_field]
            if place_val and route_val and place_val != route_val:
                raise ValueError(
                    f"Conflicting {side} routing layer overrides: "
                    f"{place_key}={place_val!r} vs {route_key}={route_val!r}"
                )
        elif route_val is not None:
            placement[place_field] = route_val
        elif layer := rt.get(rt_key):
            placement[place_field] = layer
        if layer := placement.get(place_field):
            rt[rt_key] = layer
        elif placement.get(place_field) == "":
            rt.pop(rt_key, None)


def write_step_config(workspace: Workspace, step: WorkspaceStep) -> Path:
    data = workspace.parameters.data
    placement, optimization, explicit_keys = _resolve(
        json_read_strict(workspace.config[_PLACEMENT]),
        optimization_baseline(workspace),
        data,
        step.name,
        workspace.pdk.name,
    )
    overrides = data.get("config_overrides", {})
    routing_path = workspace.config.get(StepEnum.ROUTING.value)
    routing = None
    if routing_path and routing_path.is_file():
        routing = read_routing_config(routing_path, overrides.get("routing"))
    rt = routing["RT"] if routing is not None else {}
    _apply_routing_layers(data, placement, explicit_keys, rt)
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
    if routing is not None and step.name in (StepEnum.PLACEMENT, StepEnum.ROUTING):
        count = validate_rt_thread_number(rt.pop("-thread_number", None))
        if count is not None:
            rt["-thread_number"] = str(count)
        _write(step_routing_config_path(workspace, step), routing)
    if step.name == StepEnum.CTS:
        cts_path = workspace.config.get(StepEnum.CTS.value)
        if cts_path and cts_path.is_file():
            cts_cfg = read_cts_config(cts_path, overrides.get("cts"))
            _write(step_cts_config_path(workspace, step), cts_cfg)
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
