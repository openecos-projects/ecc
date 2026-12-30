"""Projection of workspace-level output controls into ``home/flow.json``."""

from copy import deepcopy

from .document import FlowDocument

OPTIONS_KEY = "options"
GEOMETRY_KEY = "geometry"
SNAPSHOT_KEY = "snapshot"
CLOCK_TREE_KEY = "clock_tree"


def geometry_snapshot_requested(workspace) -> bool:
    """Return the snapshot control, retaining capture for existing workspaces."""
    return _control_value(workspace, "geometry.snapshot") is True


def geometry_snapshot_codec(workspace) -> str:
    return str(_control_value(workspace, "geometry.snapshot_codec"))


def _control_value(workspace, name: str):
    from chipcompiler.data.parameter_schema import lookup_schema
    from chipcompiler.data.workspace.parameters import workspace_param_value

    schema = lookup_schema(name)
    assert schema is not None
    return workspace_param_value(workspace, schema)


def skip_display_plots_requested(workspace) -> bool:
    """Return whether the workspace suppresses display-only outputs."""
    return _control_value(workspace, "flow.skip_display_plots") is True


def clock_tree_requested(workspace) -> bool:
    """Clock-tree visualization is enabled by default and requires geometry snapshots."""
    return _control_value(workspace, "geometry.clock_tree") is True and geometry_snapshot_requested(
        workspace
    )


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
    geometry = {} if not isinstance(geometry, dict) else deepcopy(geometry)
    geometry[SNAPSHOT_KEY] = geometry_snapshot_requested(workspace)
    geometry[CLOCK_TREE_KEY] = clock_tree_requested(workspace)
    options[GEOMETRY_KEY] = geometry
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
