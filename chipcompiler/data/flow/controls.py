"""Projection of workspace-level output controls into ``home/flow.json``."""

from collections.abc import Mapping
from copy import deepcopy
from typing import Literal, get_args

from .document import FlowDocument

OPTIONS_KEY = "options"
GEOMETRY_KEY = "geometry"
SNAPSHOT_KEY = "snapshot"
CLOCK_TREE_KEY = "clock_tree"
CLOCK_TREE_DEFAULT = True

GeometryMode = Literal["eager", "lazy", "off"]
GEOMETRY_MODES = get_args(GeometryMode)
DEFAULT_MODE: GeometryMode = "eager"
MODE_PARAM = "geometry.mode"
SNAPSHOT_ALIAS = "geometry.snapshot"
_UNSET = object()


def canonical_key(key: str) -> str:
    return MODE_PARAM if key == SNAPSHOT_ALIAS else key


def snapshot_mode(value: object, explicit_mode: object = _UNSET) -> GeometryMode:
    if not isinstance(value, bool):
        raise ValueError("geometry.snapshot must be a boolean")
    mode: GeometryMode = "eager" if value else "off"
    if explicit_mode is not _UNSET and explicit_mode != mode:
        raise ValueError("Conflicting geometry.mode and geometry.snapshot in the same layer")
    return mode


def normalize_geometry_layer(values: Mapping[str, object]) -> dict[str, object]:
    """Canonicalize one explicit input layer, never a derived output projection."""
    layer = dict(values)
    if SNAPSHOT_ALIAS in layer:
        layer[MODE_PARAM] = snapshot_mode(layer.pop(SNAPSHOT_ALIAS), layer.get(MODE_PARAM, _UNSET))
    return layer


def stored_geometry_mode(geometry: object) -> GeometryMode:
    if not isinstance(geometry, dict):
        raise ValueError("geometry must be a table")
    if SNAPSHOT_KEY in geometry:
        return snapshot_mode(geometry[SNAPSHOT_KEY], geometry.get("mode", _UNSET))
    mode = geometry.get("mode", DEFAULT_MODE)
    if mode not in GEOMETRY_MODES:
        raise ValueError("geometry.mode must be eager, lazy or off")
    return mode


def geometry_mode(workspace) -> GeometryMode:
    return stored_geometry_mode(workspace.parameters.data.get(GEOMETRY_KEY, {}))


def geometry_snapshot_requested(workspace) -> bool:
    return geometry_mode(workspace) != "off"


def replay_requested(workspace) -> bool:
    """Preserve the Replay preference while snapshots are disabled."""
    data = workspace.parameters.data.get("replay", {})
    enabled = data.get("enabled", True) if isinstance(data, dict) else None
    if type(enabled) is not bool:
        raise ValueError("replay.enabled must be a boolean")
    return enabled and geometry_snapshot_requested(workspace)


def skip_display_plots_requested(workspace) -> bool:
    """Return whether the workspace suppresses display-only outputs."""
    return workspace.parameters.data.get("skip_display_plots") is True


def clock_tree_requested(workspace) -> bool:
    """Clock-tree visualization is enabled by default and requires geometry snapshots."""
    if not geometry_snapshot_requested(workspace):
        return False
    geometry = workspace.parameters.data.get(GEOMETRY_KEY, {})
    return geometry.get(CLOCK_TREE_KEY, CLOCK_TREE_DEFAULT) is True


def project_flow_options(workspace) -> bool:
    """Write the effective output controls into the in-memory flow document.

    Unknown option fields are retained so the ledger remains a forward-compatible
    extension surface. Returns whether the in-memory document changed.
    """
    flow = getattr(workspace, "flow", None)
    if flow is None:
        return False
    steps = getattr(flow, "steps", None)
    if callable(steps):
        steps()
    data = getattr(flow, "data", None)
    if not isinstance(data, dict):
        data = FlowDocument()
        flow.data = data

    options = data.get(OPTIONS_KEY)
    options = {} if not isinstance(options, dict) else deepcopy(options)
    geometry = options.get(GEOMETRY_KEY)
    geometry = {} if not isinstance(geometry, dict) else geometry
    geometry["mode"] = geometry_mode(workspace)
    geometry[SNAPSHOT_KEY] = geometry["mode"] != "off"
    geometry[CLOCK_TREE_KEY] = clock_tree_requested(workspace)
    options[GEOMETRY_KEY] = geometry
    replay = options.get("replay")
    replay = {} if not isinstance(replay, dict) else replay
    replay["enabled"] = replay_requested(workspace)
    options["replay"] = replay
    changed = data.get(OPTIONS_KEY) != options
    data[OPTIONS_KEY] = options

    return changed


def keep_step_data(workspace) -> bool:
    import os

    if os.environ.get("ECC_KEEP_STEP_DATA") == "1":
        return True
    data = getattr(getattr(workspace, "parameters", None), "data", {})
    return data.get("keep_step_data") is True or data.get("_flow", {}).get("keep_step_data") is True


def declared_step_subprocess(data: FlowDocument) -> bool | None:
    """Read an explicit choice, rejecting malformed saved preferences."""
    options = data.get("options", {})
    if not isinstance(options, dict):
        raise ValueError("flow.options must be an object")
    execution = options.get("execution", {})
    if not isinstance(execution, dict):
        raise ValueError("flow.options.execution must be an object")
    if "step_subprocess" not in execution:
        return None
    value = execution["step_subprocess"]
    if not isinstance(value, bool):
        raise ValueError("flow.options.execution.step_subprocess must be a boolean")
    return value
