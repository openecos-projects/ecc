"""Projection of workspace-level output controls into ``home/flow.json``."""

import os
from copy import deepcopy

from chipcompiler.utility.env import env_flag

from .document import FlowDocument

OPTIONS_KEY = "options"
GEOMETRY_KEY = "geometry"
SNAPSHOT_KEY = "snapshot"
CLOCK_TREE_KEY = "clock_tree"
ENV_DISABLE_REPLAY = "ECC_DISABLE_REPLAY"


def replay_disabled_by_env() -> bool:
    """Return True when Replay capture is explicitly disabled by environment."""
    return env_flag(ENV_DISABLE_REPLAY) is True


def replay_requested(workspace) -> bool:
    """Read the canonical ``replay.enabled`` parameter with env/headless gating.

    Missing means enabled unless ``ECC_DISABLE_REPLAY`` is set or headless
    geometry mode is active without an explicit ``replay.enabled`` override.
    """
    data = workspace.parameters.data.get("replay", {})
    explicit = isinstance(data, dict) and "enabled" in data
    enabled = data.get("enabled", True) if isinstance(data, dict) else None
    if type(enabled) is not bool:
        raise ValueError("replay.enabled must be a boolean")
    if replay_disabled_by_env():
        return False
    if not explicit and os.environ.get("ECC_GEOMETRY_MODE") == "headless":
        return False
    return enabled


def geometry_snapshot_requested(workspace) -> bool:
    """Return the snapshot control, retaining capture for existing workspaces."""
    from chipcompiler.data.parameter_schema import lookup_schema
    from chipcompiler.data.workspace.parameters import workspace_param_value

    schema = lookup_schema("geometry.snapshot")
    assert schema is not None
    return workspace_param_value(workspace, schema) is True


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
    geometry = {} if not isinstance(geometry, dict) else deepcopy(geometry)
    geometry[SNAPSHOT_KEY] = geometry_snapshot_requested(workspace)
    geometry[CLOCK_TREE_KEY] = clock_tree_requested(workspace)
    options[GEOMETRY_KEY] = geometry
    changed = data.get(OPTIONS_KEY) != options
    data[OPTIONS_KEY] = options

    return changed


def filler_clock_tree_capture_requested(workspace) -> bool:
    """Return whether filler should run TYPICAL-25C RCX+iSTA for clock-tree visualization."""
    if not clock_tree_requested(workspace):
        return False
    override = env_flag("ECC_SKIP_FILLER_CLOCK_TREE")
    if override is not None:
        return not override
    if os.environ.get("ECC_GEOMETRY_MODE") == "headless":
        return False
    if skip_display_plots_requested(workspace):
        return False
    try:
        if not replay_requested(workspace):
            return False
    except ValueError:
        pass
    return True


def synthesis_power_requested(workspace) -> bool:
    """Return whether post-synthesis STA should run optional iPW power estimation."""
    override = env_flag("ECC_SKIP_SYNTH_POWER")
    if override is not None:
        return not override
    data = getattr(getattr(workspace, "parameters", None), "data", {})
    synth = data.get("synthesis")
    if isinstance(synth, dict) and isinstance(synth.get("estimate_power"), bool):
        return synth["estimate_power"]
    if os.environ.get("ECC_GEOMETRY_MODE") == "headless":
        return False
    return not skip_display_plots_requested(workspace)


def synthesis_output_sdf_requested() -> bool:
    """Post-synthesis SDF has no parasitics or downstream consumer; disabled by default."""
    return env_flag("ECC_SYNTH_OUTPUT_SDF") is True


def keep_step_data(workspace) -> bool:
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
