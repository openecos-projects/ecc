"""Select Sizer setup and hold scenarios and their Liberty models."""

import math
from pathlib import Path

from chipcompiler.data.pdk.profiles import require_installed_liberty
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.utility import json_read


def _placement_wire_rc(workspace: Workspace) -> tuple[str, float, float] | None:
    """Read the optional placement wire RC pair from the hold-stage config."""
    config = _hold_stage_config(workspace)
    placement_config = config.get("placement_wire_rc", config)
    if not isinstance(placement_config, dict):
        raise ValueError("sizer hold_stage placement_wire_rc must be an object")
    config = placement_config
    corner = str(config.get("corner", config.get("placement_wire_rc_corner", ""))).strip()
    resistance = config.get(
        "resistance_ohm_per_um", config.get("placement_wire_resistance_ohm_per_um")
    )
    capacitance = config.get(
        "capacitance_pf_per_um", config.get("placement_wire_capacitance_pf_per_um")
    )
    if resistance is None and capacitance is None:
        return None
    if resistance is None or capacitance is None:
        raise ValueError(
            "sizer placement wire resistance and capacitance must be configured together"
        )
    if not corner:
        raise ValueError("sizer placement wire RC corner must be non-empty")
    try:
        resistance = float(resistance)
        capacitance = float(capacitance)
    except (TypeError, ValueError) as error:
        raise ValueError("sizer placement wire RC values must be numeric") from error
    if not math.isfinite(resistance) or resistance <= 0:
        raise ValueError("sizer placement wire resistance must be positive and finite")
    if not math.isfinite(capacitance) or capacitance <= 0:
        raise ValueError("sizer placement wire capacitance must be positive and finite")
    return corner, resistance, capacitance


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
    config = _hold_stage_config(workspace)
    default_mode = "global_routing" if "global_routing_rc" in config else "placement"
    mode = str(config.get("rc_mode", default_mode)).strip()
    if mode not in ("global_routing", "placement"):
        raise ValueError("sizer hold_stage rc_mode must be global_routing or placement")
    return mode


def _global_routing_rc(workspace: Workspace) -> tuple[str, dict, dict]:
    raw = _hold_stage_config(workspace).get("global_routing_rc", {})
    return _validate_global_routing_rc(raw, stage="hold_stage")


def _setup_global_routing_rc(workspace: Workspace) -> tuple[str, dict, dict] | None:
    raw = _setup_stage_config(workspace).get("global_routing_rc", {})
    if raw == {}:
        return None
    return _validate_global_routing_rc(raw, stage="setup_stage")


def _validate_global_routing_rc(raw: object, *, stage: str) -> tuple[str, dict, dict]:
    if not isinstance(raw, dict):
        raise ValueError(f"sizer {stage} global_routing_rc must be an object")
    corner = raw.get("corner")
    layers = raw.get("layers", {})
    vias = raw.get("vias", {})
    if (
        not isinstance(corner, str)
        or not corner.strip()
        or not isinstance(layers, dict)
        or not isinstance(vias, dict)
    ):
        raise ValueError("sizer global_routing_rc requires corner, layers and vias")
    if not layers:
        raise ValueError("sizer global_routing_rc.layers must not be empty")
    for name, value in layers.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            raise ValueError("sizer global_routing_rc layer entries must be objects")
        try:
            resistance = float(value["resistance_ohm_per_um"])
            capacitance = float(value["capacitance_pf_per_um"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"invalid RC values for global routing layer {name}") from error
        if not math.isfinite(resistance) or resistance <= 0:
            raise ValueError(f"global routing layer {name} resistance must be positive")
        if not math.isfinite(capacitance) or capacitance <= 0:
            raise ValueError(f"global routing layer {name} capacitance must be positive")
    for name, value in vias.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            raise ValueError("sizer global_routing_rc via entries must be objects")
        try:
            resistance = float(value["resistance_ohm"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"invalid RC value for global routing via {name}") from error
        if not math.isfinite(resistance) or resistance <= 0:
            raise ValueError(f"global routing via {name} resistance must be positive")
    return corner.strip(), layers, vias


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
