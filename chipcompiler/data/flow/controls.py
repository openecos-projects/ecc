"""Projection of workspace-level output controls into ``home/flow.json``."""

from copy import deepcopy

from .document import FlowDocument

OPTIONS_KEY = "options"
GEOMETRY_KEY = "geometry"
SNAPSHOT_KEY = "snapshot"
CLOCK_TREE_KEY = "clock_tree"


def geometry_snapshot_requested(workspace) -> bool:
    """Return the snapshot control, retaining capture for existing workspaces."""
    from chipcompiler.data.parameter_schema import lookup_schema
    from chipcompiler.data.workspace.parameters import workspace_param_value

    schema = lookup_schema("geometry.snapshot")
    assert schema is not None
    return workspace_param_value(workspace, schema) is True


def replay_requested(workspace) -> bool:
    """Preserve the Replay preference while snapshots are disabled."""
    data = workspace.parameters.data.get("replay", {})
    enabled = data.get("enabled", True) if isinstance(data, dict) else None
    if type(enabled) is not bool:
        raise ValueError("replay.enabled must be a boolean")
    return enabled and geometry_snapshot_requested(workspace)


def skip_display_plots_requested(workspace) -> bool:
    """Return whether the workspace suppresses display-only outputs."""
    from chipcompiler.data.parameter_schema import lookup_schema
    from chipcompiler.data.workspace.parameters import workspace_param_value

    schema = lookup_schema("flow.skip_display_plots")
    assert schema is not None
    return workspace_param_value(workspace, schema) is True


def clock_tree_requested(workspace) -> bool:
    """Clock-tree visualization is enabled by default and requires geometry snapshots."""
    from chipcompiler.data.parameter_schema import lookup_schema
    from chipcompiler.data.workspace.parameters import workspace_param_value

    schema = lookup_schema("geometry.clock_tree")
    if schema is None:
        return False
    value = workspace_param_value(workspace, schema)
    return value is True and geometry_snapshot_requested(workspace)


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
    geometry[SNAPSHOT_KEY] = geometry_snapshot_requested(workspace)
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
