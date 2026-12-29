"""Public parameters for the ECC Sizer timing-optimization step."""

from .common import ParamSchema, config_param

_VT_SUFFIXES = ("vt_suffixes",)
_SETUP_RC = ("setup_stage", "global_routing_rc")
_HOLD_RC = ("hold_stage", "global_routing_rc")
_WIRE = ("hold_stage", "placement_wire_rc")
_CORNER = (*_WIRE, "corner")
_RESISTANCE = (*_WIRE, "resistance_ohm_per_um")
_CAPACITANCE = (*_WIRE, "capacitance_pf_per_um")
_WIRE_VALUES = (_RESISTANCE, _CAPACITANCE)
_MODEL_INPUTS = (_VT_SUFFIXES, _SETUP_RC, _HOLD_RC, _CORNER, *_WIRE_VALUES)


def is_model_input(schema: ParamSchema) -> bool:
    """Library and interconnect characterization belongs to the experiment setup."""
    target = schema.config_target
    return target is not None and target.config_key == "sizer" and target.json_path in _MODEL_INPUTS


def is_placement_wire_value(schema: ParamSchema) -> bool:
    """Both optional wire coefficients require a positive value when supplied."""
    target = schema.config_target
    return target is not None and target.config_key == "sizer" and target.json_path in _WIRE_VALUES


SCHEMAS = (
    config_param(
        "timing_opt.vt_suffixes",
        "sizer",
        _VT_SUFFIXES,
        [],
        applies="cts, routing, timing_optimization",
        description="Ordered VT cell-name suffixes, slow to fast, for the Sizer hold-only pass.",
        quality_topics=("hold",),
    ),
    config_param(
        "timing_opt.setup_global_routing_rc",
        "sizer",
        _SETUP_RC,
        {},
        applies="placement, cts, routing, timing_optimization",
        description=(
            "Per-layer and via RC written to the setup/DRV setRCFile. Values "
            "use ohm/um, pF/um and ohm. An empty object keeps techLEF RC."
        ),
        type="json",
        quality_topics=("setup", "drv"),
    ),
    config_param(
        "timing_opt.hold_margin",
        "sizer",
        ("hold_stage", "hold_margin"),
        0.1,
        applies="cts, routing, timing_optimization",
        unit="ns",
        range=(0.0, None),
        description="Additional hold slack margin in ns for the Sizer hold-only pass.",
        quality_topics=("hold", "setup"),
    ),
    config_param(
        "timing_opt.hold_rc_mode",
        "sizer",
        ("hold_stage", "rc_mode"),
        "global_routing",
        applies="cts, routing, timing_optimization",
        choices=("global_routing", "placement"),
        description="Parasitic model used by the Sizer hold-only pass.",
        quality_topics=("hold",),
    ),
    config_param(
        "timing_opt.global_routing_rc",
        "sizer",
        _HOLD_RC,
        {},
        applies="cts, routing, timing_optimization",
        description=(
            "Per-layer and via RC written to the hold-stage setRCFile. Values "
            "use ohm/um, pF/um and ohm. Supply characterized data "
            "from the PDK release in use."
        ),
        type="json",
        quality_topics=("hold",),
    ),
    config_param(
        "timing_opt.placement_wire_rc_corner",
        "sizer",
        _CORNER,
        "",
        applies="cts, routing, timing_optimization",
        description=(
            "Source corner label for the configured placement unit wire RC; "
            "must match the PDK release in use."
        ),
    ),
    config_param(
        "timing_opt.placement_wire_resistance_ohm_per_um",
        "sizer",
        _RESISTANCE,
        0.0,
        applies="cts, routing, timing_optimization",
        unit="ohm/um",
        description=(
            "Placement wire resistance in ohm/um for the selected hold-pass parasitic model. "
            "A supplied value must be positive and finite."
        ),
    ),
    config_param(
        "timing_opt.placement_wire_capacitance_pf_per_um",
        "sizer",
        _CAPACITANCE,
        0.0,
        applies="cts, routing, timing_optimization",
        unit="pF/um",
        description=(
            "Placement wire capacitance in pF/um for the selected hold-pass parasitic model. "
            "A supplied value must be positive and finite."
        ),
    ),
)
