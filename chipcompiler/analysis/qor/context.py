"""Read workspace identity, parameter settings and flow state for historical QoR reports."""

import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from chipcompiler.data.config_params.capabilities import DIE_MODE, workspace_outline
from chipcompiler.data.config_params.common import ParamSchema
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.flow.selection import resolve_no_clock
from chipcompiler.data.parameter_schema import (
    lookup_schema,
    parse_value,
    validate_schema_type,
    validate_value,
)
from chipcompiler.data.parameter_targets import MISSING, stored_value
from chipcompiler.data.step_parameters import split_step_key, step_value
from chipcompiler.data.workspace.config_overrides import CONFIG_OVERRIDES_KEY
from chipcompiler.data.workspace.paths import workspace_config_key_path
from chipcompiler.data.workspace.sdc import NO_CLOCK_FREQUENCY_MHZ
from chipcompiler.utility.json import JsonObject, finite_number, json_read, json_read_object
from chipcompiler.utility.path import path_is_within


def _schema(key: str) -> ParamSchema:
    schema = lookup_schema(key)
    assert schema is not None, f"Missing QoR parameter schema for {key}"
    return schema


_HOLD = _schema("timing_opt.hold_margin")
_DEFAULT_MARGIN = finite_number(_HOLD.default)
assert _DEFAULT_MARGIN is not None
DEFAULT_HOLD_MARGIN = float(_DEFAULT_MARGIN)


def flow_records(workspace, workspace_root: Path) -> list[FlowStepEntry]:
    flow = getattr(workspace, "flow", None)
    data = getattr(flow, "data", None)
    if not isinstance(data, dict) or not data:
        # load_workspace leaves flow.data empty; the persisted ledger is the
        # source of truth and enforces the current schema.
        from chipcompiler.data.flow.document import load_flow_document

        path = workspace_root / "home/flow.json"
        data = load_flow_document(path) if path_is_within(path, workspace_root) else {}
    steps = data.get("steps") if isinstance(data, dict) else None
    if not isinstance(steps, list):
        return []
    return [
        cast(FlowStepEntry, raw)
        for raw in steps
        if isinstance(raw, dict) and isinstance(raw.get("name"), str)
    ]


def flow_states(records: list[FlowStepEntry]) -> dict:
    states = {}
    for raw in records:
        state = raw.get("state")
        states[raw["name"]] = state if isinstance(state, str) else ""
    return states


def parameters(workspace, workspace_root: Path) -> dict:
    parameters = getattr(getattr(workspace, "parameters", None), "data", None)
    if isinstance(parameters, dict):
        return parameters
    from chipcompiler.data.workspace.config import load_workspace_config

    try:
        if path_is_within(workspace_root / "home/params.toml", workspace_root):
            return load_workspace_config(workspace_root)
        return {}
    except (OSError, ValueError):
        return {}


def _is_no_clock_parameters(parameters: dict) -> bool:
    raw_flow = parameters.get("_flow")
    flow_config = raw_flow if isinstance(raw_flow, Mapping) else None
    materials = parameters if ("clock" in parameters or "clock_port" in parameters) else None
    try:
        return resolve_no_clock(flow_config, materials=materials).enabled
    except ValueError:
        return False


def resolve_parameters(parameters: dict, warnings: list) -> tuple:
    """Resolve (tclk_ns, profile, power_budget_uw) from flat parameters."""
    tclk_ns = None
    frequency_max = parameters.get("frequency_max")
    no_clock_enabled = _is_no_clock_parameters(parameters)
    if frequency_max is not None:
        freq = finite_number(frequency_max)
        if freq is not None and freq > 0:
            tclk_ns = 1000.0 / float(freq)
        elif no_clock_enabled and freq == 0:
            tclk_ns = 1000.0 / NO_CLOCK_FREQUENCY_MHZ
        elif isinstance(frequency_max, (int, float)) and not isinstance(frequency_max, bool):
            warnings.append("frequency_max must be positive; timing quality is UNKNOWN")
    elif no_clock_enabled:
        tclk_ns = 1000.0 / NO_CLOCK_FREQUENCY_MHZ

    profile_schema = _schema("qor.profile")
    profile = parameters.get("qor_profile")
    if profile is None or profile == "":
        profile = profile_schema.default
    elif profile_schema.choices and profile not in profile_schema.choices:
        warnings.append(f"unknown qor_profile {profile!r}; using {profile_schema.default!r}")
        profile = profile_schema.default

    budget = parameters.get("qor_power_budget_w")
    power_budget_uw = None
    if budget is not None:
        finite_budget = finite_number(budget)
        if finite_budget is not None and finite_budget > 0:
            power_budget_uw = float(finite_budget) * 1e6
        elif finite_budget != 0:
            # 0 disables the budget; anything else non-positive is invalid.
            warnings.append("qor_power_budget_w must be a positive number; power quality UNKNOWN")
    return tclk_ns, profile, power_budget_uw


def read_raw_params_toml(workspace_root: Path) -> dict:
    path = workspace_root / "home" / "params.toml"
    if not path_is_within(path, workspace_root) or not path.is_file():
        return {}
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def detect_pdk_identity(workspace, raw_toml: Mapping) -> tuple[str | None, str | None]:
    pdk_table = raw_toml.get("pdk")
    pdk_map = pdk_table if isinstance(pdk_table, Mapping) else {}
    pdk_id = pdk_map.get("name")
    if not isinstance(pdk_id, str) or not pdk_id.strip():
        pdk_obj = getattr(workspace, "pdk", None)
        pdk_id = getattr(pdk_obj, "name", None)
    pdk_id_str = pdk_id.strip() if isinstance(pdk_id, str) and pdk_id.strip() else None

    pdk_version: str | None = None
    raw_root = pdk_map.get("root")
    if isinstance(raw_root, str) and raw_root.strip():
        pdk_version = Path(raw_root.strip()).name
    return pdk_id_str, pdk_version


def detect_mpc66(workspace_root: Path, design: str) -> bool:
    if design.lower().startswith("mpc66"):
        return True
    project_json = workspace_root.parent / "project.json"
    if project_json.is_file():
        data = json_read(project_json)
        if isinstance(data, dict) and isinstance(data.get("mpc"), dict):
            mpc = data["mpc"]
            text = " ".join(
                str(mpc.get(k) or "")
                for k in ("contract_version", "interface_name", "display_name", "resource_id")
            ).lower()
            if "mpc66" in text or "mpc" in text:
                return True
    return False


def _config(root: Path, key: str) -> JsonObject:
    path = workspace_config_key_path(root, key)
    if path and path_is_within(path, root) and not path.exists():
        legacy = {"placeopt": "dreamplace", "optimization": "sizer"}.get(key)
        if legacy:
            path = workspace_config_key_path(root, legacy)
    if path and path_is_within(path, root) and path.is_file():
        return json_read_object(path)
    return JsonObject()


def _setting(config: JsonObject, path: tuple[str, ...]) -> object:
    for key in path[:-1]:
        config = config.get_obj(key)
    return config.get(path[-1], MISSING)


def _resolved_value(
    root: Path,
    key: str,
    parameters: JsonObject,
    creation: JsonObject,
) -> object:
    """Current settings and generated config precede creation-time provenance.

    An explicit but malformed current value is unknown. Only absence permits
    falling back to a previous layer. Preserve zero and decode numeric strings
    using the registered type (notably the CTS template's fanout).
    """
    step, name = split_step_key(key)
    schema = _schema(name)
    raw = step_value(parameters, step, name, MISSING) if step else MISSING
    if raw is MISSING and schema.maps_to is not None:
        raw = stored_value(parameters, schema.maps_to)
    if raw is MISSING and schema.param == "floorplan.core_util":
        raw = parameters.get_obj("core").get("utilization", MISSING)
    target = schema.config_target
    if raw is MISSING and target:
        patch = parameters.get_obj(CONFIG_OVERRIDES_KEY).get_obj(target.config_key)
        raw = _setting(patch, target.json_path)
        if raw is MISSING:
            raw = _setting(_config(root, target.config_key), target.json_path)
        if raw is not MISSING:
            raw = target.parse(raw)
    if raw is MISSING:
        raw = creation.get(key)
    if isinstance(raw, str):
        try:
            raw = parse_value(raw, schema)
        except ValueError:
            return None
    value, error = validate_schema_type(raw, schema)
    return None if error or validate_value(value, schema) else value


def fixed_outline(workspace_root: Path, parameters: Mapping) -> bool | None:
    """Do not recommend utilization edits on a fixed or unresolved outline."""
    target = _schema(DIE_MODE).config_target
    assert target is not None
    active = _setting(_config(workspace_root, target.config_key), target.json_path)
    return workspace_outline(active, parameters)


def extract_knobs_and_vt(
    workspace_root: Path, parameters: Mapping
) -> tuple[dict[str, object], bool]:
    current = JsonObject(parameters)
    cli_path = workspace_root / "home" / "cli-param-overrides.json"
    creation = (
        json_read_object(cli_path)
        if path_is_within(cli_path, workspace_root) and cli_path.is_file()
        else JsonObject()
    )
    keys = (
        "timing_opt.hold_margin",
        "floorplan.core_util",
        "cts.max_fanout",
        "cts.skew_bound",
        "synthesis.strategy",
        "route.RT.-enable_timing",
        "placement:place.cell_padding_sites",
        "placement:place.target_density",
        "placement:place.routability_opt_flag",
        "placement:place.timing_objective_lane",
        "placement:place.timing_sizing_action",
        "floorplan.die_builder.mode",
        "floorplan.die_builder.die_size.width_micron",
        "floorplan.die_builder.die_size.height_micron",
    )
    knobs = {key: _resolved_value(workspace_root, key, current, creation) for key in keys}
    liberty = _config(workspace_root, "sta").get_list("liberty")
    lvt_active = parameters.get("lvt_active") is True or any(
        "LVT" in str(entry.get("file") or entry.get("path") or "").upper()
        for entry in liberty
        if isinstance(entry, Mapping)
    )
    return knobs, lvt_active
