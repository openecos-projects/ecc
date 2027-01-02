"""Workspace-local parameter persistence shared by Engine and CLI."""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import cast

from chipcompiler.data.config_params.common import WORKSPACE_WIDE, ConfigTarget, ParamSchema
from chipcompiler.data.config_params.floorplan import (
    FLOORPLAN_MODE_PARAMS,
    floorplan_mode_defaults,
    is_explicit_core_margin,
)
from chipcompiler.data.flow.controls import (
    MODE_PARAM,
    SNAPSHOT_ALIAS,
    geometry_mode,
    geometry_snapshot_requested,
    snapshot_mode,
    stored_geometry_mode,
)
from chipcompiler.data.parameter import update_parameters
from chipcompiler.data.parameter_schema import (
    ResolvedParam,
    build_backend_overrides,
    lookup_schema,
)
from chipcompiler.data.step_parameters import (
    ParameterStepError,
    check_parameter_step,
    is_step_scoped,
    set_step_value,
    step_value,
    unset_step_value,
)
from chipcompiler.data.tool.config_reads import step_config_reads
from chipcompiler.data.workspace.config_overrides import CONFIG_OVERRIDES_KEY
from chipcompiler.data.workspace.sdc_inputs import validate_frequency_edit
from chipcompiler.utility import json_read

WORKSPACE_PARAM_OVERRIDES_KEY = "workspace_param_overrides"
# Layer (``ecc.toml`` / ``cli``) that supplied each explicit parameter at creation.
PARAM_SOURCES_KEY = "_param_sources"
_MISSING = object()


def workspace_param_step(schema, workspace=None, step: str | None = None) -> str | None:
    """The earliest flow step a parameter change invalidates.

    A step-scoped parameter invalidates the *step* whose value changed. Any
    other parameter invalidates from the earliest flow step that either is
    one of its declared steps or reads a field it writes
    (:func:`~chipcompiler.data.tool.config_reads.step_config_reads`): a routing
    layer also written into the floorplan ``db`` config invalidates the
    floorplan, while a router thread count invalidates only routing.
    A workspace-wide parameter invalidates the Workspace's first step.
    Without a Workspace the declared order decides (``"all"`` for a
    workspace-wide parameter).
    """
    if schema.output_only:
        return None
    if schema.pdk_target is not None:
        raise ValueError(f"{schema.param} requires a full workspace refresh")
    if is_step_scoped(schema) and step is not None:
        return check_parameter_step(schema, step)
    first = first_parameter_reader(schema, parameter_flow_steps(workspace))
    if first is not None:
        return first
    return WORKSPACE_WIDE if schema.workspace_wide else schema.steps[0]


def first_parameter_reader(
    schema: ParamSchema, flow: Sequence[tuple[str, str | None]], step: str | None = None
) -> str | None:
    """The first affected step in a concrete plan, or None outside the plan."""
    if schema.output_only or schema.pdk_target is not None or not flow:
        return None
    if schema.workspace_wide:
        return flow[0][0]
    if step is not None and is_step_scoped(schema):
        return step if schema.applies_to(step) and any(name == step for name, _ in flow) else None
    targets = () if is_step_scoped(schema) else schema.config_targets
    for name, tool in flow:
        reads = step_config_reads(name, tool)
        if schema.applies_to(name) or any(
            read.overlaps(target.config_key, target.json_path)
            for read in reads
            for target in targets
        ):
            return name
    return None


def parameter_flow_steps(workspace) -> list[tuple[str, str | None]]:
    """``(name, tool)`` of each step of *workspace*'s flow, in order."""
    if workspace is None:
        return []
    # ``load_workspace`` keeps the flow ledger lazy; the accessor hydrates it.
    flow = workspace.flow
    steps = flow.steps() if hasattr(flow, "steps") else flow.data.get("steps", [])
    return [
        (str(item.get("name", "")), item.get("tool"))
        for item in steps
        if isinstance(item, dict) and item.get("name")
    ]


def _active_io_mode(workspace) -> object:
    override = _nested_value(
        workspace.parameters.data,
        (CONFIG_OVERRIDES_KEY, "floorplan", "io_placer", "mode"),
    )
    if override is not _MISSING:
        return override
    mode_schema = lookup_schema("floorplan.io_placer.mode")
    assert mode_schema is not None
    if mode_schema.param in workspace.pending_config_resets:
        return workspace.pending_config_resets[mode_schema.param]
    if workspace.config and workspace.config.get("floorplan"):
        return _config_target_value(workspace, mode_schema, mode_schema.default, strict=False)
    return mode_schema.default


def workspace_param_default(workspace, schema) -> object:
    """The default in this workspace's PDK and IO-placement mode."""
    pdk = str(workspace.parameters.data.get("pdk") or "") or None
    if schema.param in FLOORPLAN_MODE_PARAMS:
        return deepcopy(
            floorplan_mode_defaults(workspace.pdk, _active_io_mode(workspace))[schema.param]
        )
    if schema.param == "cts.buffer_type" and getattr(workspace.pdk, "buffers", None):
        return list(workspace.pdk.buffers)
    return schema.default_for(pdk)


def workspace_param_value(
    workspace, schema, *, step: str | None = None, strict: bool = False
) -> object:
    """The value *schema* holds in *workspace* (at *step* for a step-scoped parameter).

    A step-scoped parameter reads the step's stored value, else the value
    the workspace baseline config carries; generated step configs are never
    read, since they are stale until the step runs again.
    """
    if schema.param == MODE_PARAM:
        return geometry_mode(workspace)
    if schema.param == SNAPSHOT_ALIAS:
        return geometry_snapshot_requested(workspace)
    if schema.pdk_target is not None:
        raise ValueError(f"{schema.param} requires a full workspace refresh")
    if step is not None and is_step_scoped(schema):
        stored = step_value(workspace.parameters.data, step, schema.param, _MISSING)
        if stored is not _MISSING:
            return stored
    default = workspace_param_default(workspace, schema)
    if schema.step_default:
        return default
    if schema.maps_to is not None:
        if schema.param == "floorplan.core_margin" and not is_explicit_core_margin(
            workspace.parameters.data
        ):
            if workspace.config and workspace.config.get("floorplan"):
                value = _config_target_value(workspace, schema, default, strict=strict)
                if isinstance(value, list):
                    return [
                        int(item) if isinstance(item, float) and item.is_integer() else item
                        for item in value
                    ]
                return value
            return default
        return _parameter_target_value(workspace.parameters.data, schema.maps_to, default)
    if schema.config_target is not None:
        return _config_target_value(workspace, schema, default, strict=strict)
    raise ValueError(f"{schema.param} has no workspace configuration target")


def _read_target(workspace, target: ConfigTarget, *, strict: bool) -> object:
    """The parameter-side value stored at *target*, or ``_MISSING``."""
    config_path = workspace.config.get(target.config_key)
    if config_path is None:
        raise ValueError(f"workspace config missing target: {target.config_key}")
    if strict:
        from chipcompiler.utility import json_read_strict

        config = json_read_strict(config_path)
        if not isinstance(config, dict):
            raise ValueError(f"workspace config must be an object: {config_path}")
    else:
        config = json_read(config_path)
    value = _nested_value(config, target.json_path)
    return value if value is _MISSING else target.parse(value)


def _config_target_value(workspace, schema, default: object, *, strict: bool) -> object:
    targets = schema.config_targets
    if all(target.element is None for target in targets):
        value = _read_target(workspace, targets[0], strict=strict)
        return default if value is _MISSING else value
    # A list parameter fanned out per element: read each element from its
    # first target; any missing element falls back to the default list.
    size = 1 + max(target.element for target in targets if target.element is not None)
    elements: list[object] = []
    for index in range(size):
        target = next((item for item in targets if item.element == index), None)
        value = _MISSING if target is None else _read_target(workspace, target, strict=strict)
        if value is _MISSING:
            return default
        elements.append(value)
    return elements


def set_workspace_param(
    workspace, schema, value: object, step: str | None = None
) -> tuple[object, str | None]:
    baseline = update_workspace_param_value(workspace, schema, value, step=step)
    return baseline, workspace_param_step(schema, workspace, _scope(schema, step))


def update_workspace_param_value(
    workspace, schema, value: object, *, step: str | None = None
) -> object:
    """Journal and apply *value*; a step-scoped parameter needs its *step*.

    Raises :class:`~chipcompiler.data.step_parameters.ParameterStepError`
    for a missing or inapplicable step.
    """
    if schema.param == SNAPSHOT_ALIAS:
        schema, value = lookup_schema(MODE_PARAM), snapshot_mode(value)
        assert schema is not None
    scope = _checked_scope(workspace, schema, step)
    validate_frequency_edit(workspace.parameters.data, schema.param, value)
    records = _override_records(workspace.parameters.data)
    record = _find_record(records, schema.param, scope)
    if record is None:
        record = {
            "key": schema.param,
            "baseline": deepcopy(workspace_param_value(workspace, schema, step=scope)),
        }
        if scope is not None:
            record["step"] = scope
            # Unset removes the step value again unless the step already had one.
            record["stored"] = (
                step_value(workspace.parameters.data, scope, schema.param, _MISSING) is not _MISSING
            )
        elif schema.has_direct_target and schema.config_target is not None:
            target = schema.config_target
            path = (CONFIG_OVERRIDES_KEY, target.config_key, *target.json_path)
            record["stored"] = _nested_value(workspace.parameters.data, path) is not _MISSING
        records.append(record)
    record["value"] = deepcopy(value)
    _set_override_records(workspace.parameters.data, records)
    _apply_workspace_value(workspace, schema, value, scope)
    return record["baseline"]


def _is_mode_default_reset(workspace, schema, baseline: object) -> bool:
    if schema.param not in FLOORPLAN_MODE_PARAMS:
        return False
    recorded = workspace.parameters.data.get(PARAM_SOURCES_KEY)
    if isinstance(recorded, dict) and schema.param in recorded:
        return False
    return baseline in (
        floorplan_mode_defaults(workspace.pdk, "auto")[schema.param],
        floorplan_mode_defaults(workspace.pdk, "io_cell")[schema.param],
    )


def _delete_nested_key(mapping: dict, path: tuple[str, ...]) -> None:
    if not path:
        return
    key = path[0]
    if len(path) == 1:
        mapping.pop(key, None)
        return
    child = mapping.get(key)
    if isinstance(child, dict):
        _delete_nested_key(child, path[1:])
        if not child:
            mapping.pop(key, None)


def unset_workspace_param(
    workspace, schema, step: str | None = None
) -> tuple[object, str | None] | None:
    if schema.param == SNAPSHOT_ALIAS:
        schema = lookup_schema(MODE_PARAM)
        assert schema is not None
    scope = _checked_scope(workspace, schema, step)
    records = _override_records(workspace.parameters.data)
    record = _find_record(records, schema.param, scope)
    if record is None:
        return None
    validate_frequency_edit(workspace.parameters.data, schema.param, record["baseline"])
    records.remove(record)
    _set_override_records(workspace.parameters.data, records)
    restored = record["baseline"]
    inherited = not record.get("stored", True)
    mode_reset = (
        scope is None
        and not record.get("stored")
        and _is_mode_default_reset(workspace, schema, restored)
    )
    if scope is not None and inherited:
        unset_step_value(workspace.parameters.data, scope, schema.param)
    elif mode_reset or (scope is None and schema.has_direct_target and inherited):
        if mode_reset:
            restored = workspace_param_default(workspace, schema)
        else:
            workspace.pending_config_resets[schema.param] = restored
        if schema.param == "floorplan.core_margin":
            pdk = str(workspace.parameters.data.get("pdk") or "").lower() or None
            core = workspace.parameters.data.setdefault("core", {})
            if isinstance(core, dict):
                core["margin"] = deepcopy(schema.default_for(pdk))
        else:
            for target in schema.config_targets:
                _delete_nested_key(
                    workspace.parameters.data,
                    (CONFIG_OVERRIDES_KEY, target.config_key, *target.json_path),
                )
    else:
        _apply_workspace_value(workspace, schema, restored, scope)
    return restored, workspace_param_step(schema, workspace, scope)


def _checked_scope(workspace, schema, step: str | None) -> str | None:
    """The validated journal scope of an edit; a step value's step must be in the flow."""
    scope = check_parameter_step(schema, _scope(schema, step))
    if scope is not None and scope not in {name for name, _tool in parameter_flow_steps(workspace)}:
        raise ParameterStepError(
            "unknown_flow_step",
            schema.param,
            scope,
            f"step {scope} is not in this workspace's flow",
        )
    return scope


def _scope(schema, step: str | None) -> str | None:
    """The journal scope of an edit: its step for a step-scoped parameter, else none."""
    return step if is_step_scoped(schema) else None


def _find_record(records: list[dict], param: str, step: str | None) -> dict | None:
    return next(
        (item for item in records if item["key"] == param and item.get("step") == step), None
    )


def workspace_param_diff(workspace) -> list[dict]:
    return _override_records(workspace.parameters.data)


def _apply_workspace_value(workspace, schema, value: object, step: str | None = None) -> None:
    if step is not None:
        set_step_value(workspace.parameters.data, step, schema.param, value)
        return
    if schema.param == MODE_PARAM:
        data = workspace.parameters.data
        data.get("geometry", {}).pop("snapshot", None)
        _migrate_source(data)
    resolved = ResolvedParam(schema.param, value, schema.default, "workspace", schema)
    update_parameters(build_backend_overrides([resolved]), workspace.parameters.data)
    if schema.maps_to is None:
        for target in schema.config_targets:
            overrides = workspace.parameters.data.setdefault(CONFIG_OVERRIDES_KEY, {})
            current = overrides.setdefault(target.config_key, {})
            for key in target.json_path[:-1]:
                child = current.get(key)
                if not isinstance(child, dict):
                    child = {}
                    current[key] = child
                current = child
            current[target.json_path[-1]] = deepcopy(target.render(value))


def _migrate_source(data: dict) -> None:
    sources = data.get(PARAM_SOURCES_KEY)
    if isinstance(sources, dict) and SNAPSHOT_ALIAS in sources:
        data[PARAM_SOURCES_KEY] = sources = sources.copy()
        sources.setdefault(MODE_PARAM, sources.pop(SNAPSHOT_ALIAS))


def canonical_workspace_parameters(parameters: Mapping[str, object]) -> dict:
    """Read legacy stored values, sources and journal as a single canonical layer."""
    data = dict(parameters)
    geometry = data.get("geometry")
    if isinstance(geometry, dict) and "snapshot" in geometry:
        data["geometry"] = geometry = geometry.copy()
        geometry["mode"] = stored_geometry_mode(geometry)
        del geometry["snapshot"]
    _migrate_source(data)
    if WORKSPACE_PARAM_OVERRIDES_KEY in data:
        _set_override_records(data, _override_records(data))
    return data


def _override_records(parameters: dict) -> list[dict]:
    raw = parameters.get(WORKSPACE_PARAM_OVERRIDES_KEY, [])
    if not isinstance(raw, list):
        return []
    records = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        if "baseline" not in item and "value" not in item:
            continue
        record = deepcopy(item)
        if record["key"] == SNAPSHOT_ALIAS:
            record["key"] = MODE_PARAM
            for field in ("baseline", "value"):
                if field in record:
                    record[field] = snapshot_mode(record[field])
        # TOML has no null: a baseline of None is stored as an absent key.
        record.setdefault("baseline", None)
        records.append(record)
    return records


def _set_override_records(parameters: dict, records: list[dict]) -> None:
    if records:
        parameters[WORKSPACE_PARAM_OVERRIDES_KEY] = [
            {key: value for key, value in record.items() if key != "baseline" or value is not None}
            for record in records
        ]
    else:
        parameters.pop(WORKSPACE_PARAM_OVERRIDES_KEY, None)


def _parameter_target_value(parameters: dict, target, default: object) -> object:
    if isinstance(target, str):
        return deepcopy(parameters.get(target, default))
    if isinstance(target, dict) and len(target) == 1:
        parent, child = next(iter(target.items()))
        nested = parameters.get(parent)
        if isinstance(nested, dict):
            return deepcopy(nested.get(child, default))
    return deepcopy(default)


def _nested_value(data: object, path: tuple[str, ...]) -> object:
    current = data
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return _MISSING
        current = cast(dict[str, object], current)[key]
    return deepcopy(current)


def _default_placeopt_threads(pdk) -> int | None:
    """Return the immutable PDK/template PlaceOpt ``num_threads`` cap, if valid."""
    from .tool_configs import tool_config

    root_dir = Path(__file__).resolve().parent.parent.parent
    template = tool_config(
        root_dir / "tools" / "ecc_placeopt" / "configs",
        "placement.json",
        pdk,
    )
    value = template.get("num_threads")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def apply_placeopt_overrides(
    base_params: dict,
    parameter_data: dict,
) -> dict:
    """Apply workspace parameter overrides to a copied PlaceOpt placement config."""
    params = deepcopy(base_params)

    placeopt_overrides = parameter_data.get("placeopt", {})
    if isinstance(placeopt_overrides, dict):
        for key, value in placeopt_overrides.items():
            params[key] = deepcopy(value)

    # Step builders reapply workspace parameters, so direct CLI patches must stay last.
    config_overrides = parameter_data.get("config_overrides", {})
    if isinstance(config_overrides, dict):
        for config_key, direct_overrides in config_overrides.items():
            if config_key.casefold() in {"placeopt", "placement"} and isinstance(
                direct_overrides, dict
            ):
                update_parameters(deepcopy(direct_overrides), params)

    return params


def refresh_placeopt_config(workspace) -> None:
    """Write the baseline PlaceOpt placement config with the shared CPU thread budget."""
    from chipcompiler.utility import json_write
    from chipcompiler.utility.threads import thread_budget

    placement = json_read(workspace.config["placeopt"])
    if not placement:
        raise FileNotFoundError(
            f"PlaceOpt config missing or corrupt: {workspace.config['placeopt']}"
        )
    placement["lef_input"] = [
        str(path) for path in [workspace.pdk.tech, *workspace.pdk.lefs] if path
    ]
    placement["base_design_name"] = workspace.design.name
    # Keep the template cap unless ECC_THREADS explicitly raises it or the host has fewer CPUs;
    # explicit PlaceOpt parameter overrides still win below.
    placement["num_threads"] = thread_budget(default=_default_placeopt_threads(workspace.pdk))
    placement = apply_placeopt_overrides(placement, workspace.parameters.data)
    json_write(workspace.config["placeopt"], placement)
