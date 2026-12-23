"""Select Sizer setup and hold scenarios and their Liberty models."""

from pathlib import Path

from chipcompiler.data.pdk.profiles import require_installed_liberty
from chipcompiler.data.tool.sizer_rc import hold_rc_mode, placement_wire_rc
from chipcompiler.data.tool.sizer_rc import (
    validate_global_routing_rc as _validate_global_routing_rc,
)
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.utility import json_read


def _placement_wire_rc(workspace: Workspace) -> tuple[str, float, float] | None:
    return placement_wire_rc(_hold_stage_config(workspace))


def _sizer_config(workspace: Workspace) -> dict:
    sizer_config = workspace.config.get("sizer")
    return json_read(sizer_config) if sizer_config else {}


def _setup_stage_config(workspace: Workspace) -> dict:
    config = _sizer_config(workspace)
    setup_stage = config.get("setup_stage", {})
    if not isinstance(setup_stage, dict):
        raise ValueError("sizer setup_stage must be an object")
    return setup_stage


def _hold_stage_config(workspace: Workspace) -> dict:
    config = _sizer_config(workspace)
    hold_stage = config.get("hold_stage", config)
    if not isinstance(hold_stage, dict):
        raise ValueError("sizer hold_stage must be an object")
    return hold_stage


def _hold_rc_mode(workspace: Workspace) -> str:
    return hold_rc_mode(_hold_stage_config(workspace))


def _global_routing_rc(workspace: Workspace) -> tuple[str, dict, dict]:
    raw = _hold_stage_config(workspace).get("global_routing_rc", {})
    return _validate_global_routing_rc(raw, stage="hold_stage")


def _setup_global_routing_rc(workspace: Workspace) -> tuple[str, dict, dict] | None:
    raw = _setup_stage_config(workspace).get("global_routing_rc", {})
    if raw == {}:
        return None
    return _validate_global_routing_rc(raw, stage="setup_stage")


def min_corner_libs(workspace: Workspace) -> list[Path]:
    """Select the hold RC scenario, including its early macro models.

    Paths are consumed verbatim: workspace configuration already anchors
    sta_ecc.json liberty paths under the PDK root, the same contract every
    other sta_ecc.json reader relies on.
    """
    config_path = workspace.config.get(StepEnum.STA.value)
    sta_config = json_read(config_path) if config_path else {}
    groups = sta_config.get("liberty", [])
    if not any(group["corner"] == "MIN" for group in groups):
        return []

    if _hold_rc_mode(workspace) == "global_routing":
        scenario = _global_routing_rc(workspace)[0]
    else:
        wire_rc = _placement_wire_rc(workspace)
        scenario = wire_rc[0] if wire_rc is not None else ""
    rc_corner = scenario.partition("/")[2]
    liberty = select_liberty_group(groups, "MIN", rc_corner)
    if liberty is None:
        raise ValueError(f"No STA Liberty group for Sizer hold corner {scenario or 'MIN'}")

    # OpenSTA remaps scene cells as libraries are read. Load explicit early
    # models last so they override the base models in Sizer's min scene.
    paths = [Path(path) for path in [*liberty["path"], *liberty.get("min_path", [])]]
    require_installed_liberty(paths)
    return paths
