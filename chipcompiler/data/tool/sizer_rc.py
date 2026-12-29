"""Sizer RC configuration rules shared by the command builder and edit validation."""

import math
from typing import cast


def placement_wire_rc(config: dict) -> tuple[str, float, float] | None:
    """Read the optional placement wire RC pair from the hold-stage config."""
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


def hold_rc_mode(config: dict) -> str:
    default_mode = "global_routing" if "global_routing_rc" in config else "placement"
    mode = str(config.get("rc_mode", default_mode)).strip()
    if mode not in ("global_routing", "placement"):
        raise ValueError("sizer hold_stage rc_mode must be global_routing or placement")
    return mode


def validate_global_routing_rc(raw: object, *, stage: str) -> tuple[str, dict, dict]:
    if not isinstance(raw, dict):
        raise ValueError(f"sizer {stage} global_routing_rc must be an object")
    config = cast(dict, raw)
    corner = config.get("corner")
    layers = config.get("layers", {})
    vias = config.get("vias", {})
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
