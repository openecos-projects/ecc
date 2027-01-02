"""Workspace-local parameter edits, their baseline journal and rebuild carry-over."""

import os
from collections.abc import Collection, Iterator, Mapping
from copy import deepcopy
from typing import TypeGuard

from chipcompiler.data.config_params.floorplan import FLOORPLAN_MODE_PARAMS
from chipcompiler.data.parameter_schema import list_schemas, lookup_schema, validate_value
from chipcompiler.data.parameter_targets import MISSING, stored_value
from chipcompiler.data.step_parameters import (
    STEP_PARAMS_KEY,
    ParameterStepError,
    check_parameter_step,
    is_step_scoped,
    step_key,
    step_values,
)
from chipcompiler.data.workspace.config_overrides import CONFIG_OVERRIDES_KEY
from chipcompiler.data.workspace.parameters import (
    PARAM_SOURCES_KEY,
    WORKSPACE_PARAM_OVERRIDES_KEY,
    canonical_workspace_parameters,
    set_workspace_param,
    unset_workspace_param,
    update_workspace_param_value,
    workspace_param_default,
    workspace_param_diff,
    workspace_param_step,
    workspace_param_value,
)
from chipcompiler.data.workspace.sdc_inputs import EXPLICIT_FREQUENCY_KEY
from chipcompiler.utility.json import JsonObject

__all__ = [
    "FLOORPLAN_MODE_PARAMS",
    "PARAM_SOURCES_KEY",
    "WORKSPACE_PARAM_OVERRIDES_KEY",
    "carried_parameters",
    "invalid_carried_parameters",
    "set_workspace_param",
    "unset_workspace_param",
    "update_workspace_param_value",
    "workspace_param_default",
    "workspace_param_diff",
    "workspace_param_step",
    "workspace_param_value",
]


def _is_dict(value: object) -> TypeGuard[dict]:
    return isinstance(value, dict)


def _entries(value: object) -> Iterator[dict]:
    """Iterate object entries of a JSON array without copying a mutable journal."""
    if isinstance(value, list):
        for item in value:
            if _is_dict(item):
                yield item


def _pdk_relative_liberty(entries: object, pdk_root: str) -> object:
    """``sta.liberty`` entries with paths under *pdk_root* in their PDK-relative form."""
    root = pdk_root.rstrip(os.sep)
    if not root or not isinstance(entries, list):
        return entries
    rebound = deepcopy(entries)
    for entry in _entries(rebound):
        for field in ("path", "min_path"):
            paths = entry.get(field)
            if isinstance(paths, list):
                entry[field] = [
                    path[len(root) + 1 :]
                    if isinstance(path, str) and path.startswith(f"{root}{os.sep}")
                    else path
                    for path in paths
                ]
    return rebound


def carried_parameters(parameters: Mapping[str, object], pdk_root: str = "") -> dict[str, object]:
    """The user-adjustable parameters a rebuilt Workspace inherits.

    Liberty paths that point inside *pdk_root* are carried PDK-relative, so a
    PDK migration re-resolves them against the new root instead of pinning the
    old one; paths outside the PDK (external macro libraries) are kept as given.

    Structural keys (design, PDK, flow, inputs) come from the new Workspace
    Spec; runtime results (die/core geometry) are regenerated. What survives is
    every stored tunable (``maps_to`` parameters) the user set, the direct
    config patch, the per-step values and the baseline journal, together with
    the record of how they were set (sources, an explicit clock frequency). A
    stored tunable still at its old PDK default is left to the new template,
    so a PDK migration picks up the new family's default instead of pinning
    the old one.
    """
    parameters = canonical_workspace_parameters(parameters)
    old_pdk = str(parameters.get("pdk") or "") or None
    explicit = _explicit_parameters(parameters)
    carried: dict[str, object] = {}
    for schema in list_schemas():
        if schema.maps_to is None:
            continue
        value = stored_value(parameters, schema.maps_to)
        if value is MISSING:
            continue
        if schema.param not in explicit and value == schema.default_for(old_pdk):
            continue
        if isinstance(schema.maps_to, str):
            carried[schema.maps_to] = deepcopy(value)
        else:
            parent, child = next(iter(schema.maps_to.items()))
            nested = carried.setdefault(parent, {})
            if _is_dict(nested):
                nested[child] = deepcopy(value)
    for key in (
        CONFIG_OVERRIDES_KEY,
        WORKSPACE_PARAM_OVERRIDES_KEY,
        PARAM_SOURCES_KEY,
        STEP_PARAMS_KEY,
        EXPLICIT_FREQUENCY_KEY,
        "sdc",
    ):
        if key in parameters:
            carried[key] = deepcopy(parameters[key])
    _rebind_liberty(carried, pdk_root)
    return carried


def _explicit_parameters(parameters: Mapping[str, object]) -> set[str]:
    """Parameters set at creation (recorded sources) or by a workspace edit (journal)."""
    sources = parameters.get(PARAM_SOURCES_KEY)
    explicit = (
        {key for key in sources if isinstance(key, str)} if isinstance(sources, Mapping) else set()
    )
    records = parameters.get(WORKSPACE_PARAM_OVERRIDES_KEY)
    for record in _entries(records):
        if isinstance(record.get("key"), str):
            explicit.add(record["key"])
    return explicit


def _rebind_liberty(carried: dict[str, object], pdk_root: str) -> None:
    patch = carried.get(CONFIG_OVERRIDES_KEY)
    sta = patch.get("sta") if _is_dict(patch) else None
    if _is_dict(sta) and "liberty" in sta:
        sta["liberty"] = _pdk_relative_liberty(sta["liberty"], pdk_root)
    records = carried.get(WORKSPACE_PARAM_OVERRIDES_KEY)
    for record in _entries(records):
        if record.get("key") == "sta.liberty":
            for field in ("value", "baseline"):
                if field in record:
                    record[field] = _pdk_relative_liberty(record[field], pdk_root)


def invalid_carried_parameters(
    carried: Mapping[str, object],
    pdk: str | None,
    flow_steps: Collection[str] | None = None,
) -> list[str]:
    """Range and choice errors of carried values under the new PDK family.

    Covers the journaled workspace edits, the direct config patch (which also
    holds the values given at creation through ``ecc.toml`` or ``--set``), the
    per-step values and the stored tunables. A step value (or step journal
    record) must name a step its parameter is declared for and, given the new
    *flow_steps*, a step of the new flow.
    """
    errors = _invalid_carried_steps(carried, flow_steps)
    for schema in list_schemas():
        if schema.maps_to is None:
            continue
        stored = stored_value(carried, schema.maps_to)
        if stored is not MISSING:
            errors.extend(validate_value(stored, schema, pdk, resolved=True))
    records = carried.get(WORKSPACE_PARAM_OVERRIDES_KEY)
    for record in _entries(records):
        if "value" not in record:
            continue
        spec = lookup_schema(str(record.get("key", "")))
        if spec is not None and spec.pdk_target is None:
            errors.extend(validate_value(record["value"], spec, pdk, resolved=True))
    for values in step_values(carried).values():
        for param, value in values.items():
            spec = lookup_schema(param)
            if spec is not None:
                errors.extend(validate_value(value, spec, pdk, resolved=True))
    patch = JsonObject(carried.get(CONFIG_OVERRIDES_KEY))
    if patch:
        for schema in list_schemas():
            target = schema.config_target
            if target is None or schema.maps_to is not None or target.element is not None:
                continue
            node: object = patch.get(target.config_key)
            for key in target.json_path:
                node = node.get(key, MISSING) if isinstance(node, Mapping) else MISSING
            if node is not MISSING:
                errors.extend(validate_value(target.parse(node), schema, pdk, resolved=True))
    return errors


def _invalid_carried_steps(
    carried: Mapping[str, object], flow_steps: Collection[str] | None
) -> list[str]:
    scoped = [(step, param) for step, values in step_values(carried).items() for param in values]
    records = carried.get(WORKSPACE_PARAM_OVERRIDES_KEY)
    scoped.extend(
        (str(record["step"]), str(record.get("key", "")))
        for record in _entries(records)
        if record.get("step") is not None
    )
    errors: list[str] = []
    for step, param in dict.fromkeys(scoped):
        schema = lookup_schema(param)
        if schema is None:
            errors.append(f"unknown parameter {param} carried at step {step}")
            continue
        try:
            check_parameter_step(schema, step)
        except ParameterStepError as exc:
            errors.append(str(exc))
            continue
        if not is_step_scoped(schema):
            errors.append(f"{param} is workspace-wide but was carried at step {step}")
        elif flow_steps is not None and step not in flow_steps:
            errors.append(f"{step_key(step, param)}: step {step} is not in the new flow")
    return errors
