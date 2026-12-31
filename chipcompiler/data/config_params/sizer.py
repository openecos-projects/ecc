"""Public parameters for PlaceOpt timing-optimization and RC scenario settings."""

from .common import ConfigTarget, ParamSchema, config_param

_UINT32_MAX = 0xFFFFFFFF


def _normalize_dr_mode(value: object) -> object:
    if isinstance(value, str) and value.strip().lower() == "verified_native_gr":
        return "verified-native-gr"
    return value


_VT_SUFFIXES = ("vt_suffixes",)
_SETUP_RC = ("setup_stage", "global_routing_rc")
_HOLD_RC = ("hold_stage", "global_routing_rc")
_WIRE = ("hold_stage", "placement_wire_rc")
_CORNER = (*_WIRE, "corner")
_RESISTANCE = (*_WIRE, "resistance_ohm_per_um")
_CAPACITANCE = (*_WIRE, "capacitance_pf_per_um")
_WIRE_VALUES = (_RESISTANCE, _CAPACITANCE)
_PLACEOPT_MODEL_INPUTS = (
    ("placeopt", "sta_backend"),
    ("placeopt", "auto_captbl"),
    ("placeopt", "early_mode"),
    ("placeopt", "allow_rc_fallback"),
    ("placeopt", "enable_wcl_setup_guard"),
)
_MODEL_INPUTS = (
    _VT_SUFFIXES,
    _SETUP_RC,
    _HOLD_RC,
    _CORNER,
    *_WIRE_VALUES,
    *_PLACEOPT_MODEL_INPUTS,
)


def is_model_input(schema: ParamSchema) -> bool:
    """Library and interconnect characterization belongs to the experiment setup."""
    target = schema.config_target
    return (
        target is not None
        and target.config_key == "optimization"
        and target.json_path in _MODEL_INPUTS
    )


def is_placement_wire_value(schema: ParamSchema) -> bool:
    """Both optional wire coefficients require a positive value when supplied."""
    target = schema.config_target
    return (
        target is not None
        and target.config_key == "optimization"
        and target.json_path in _WIRE_VALUES
    )


SCHEMAS = (
    config_param(
        "timing_opt.vt_suffixes",
        "optimization",
        _VT_SUFFIXES,
        [],
        applies="cts,routing",
        description="Ordered VT cell-name suffixes, slow to fast, for PlaceOpt optimization.",
        quality_topics=("hold",),
    ),
    config_param(
        "timing_opt.setup_global_routing_rc",
        "optimization",
        _SETUP_RC,
        {},
        applies="cts,routing",
        description=(
            "Per-layer and via RC written to the setup/DRV setRCFile. Values "
            "use ohm/um, pF/um and ohm. An empty object keeps techLEF RC."
        ),
        type="json",
        quality_topics=("setup", "drv"),
    ),
    config_param(
        "timing_opt.hold_margin",
        "optimization",
        ("hold_stage", "hold_margin"),
        0.1,
        applies="cts,routing",
        unit="ns",
        range=(0.0, None),
        description="Additional hold slack margin in ns for PlaceOpt hold optimization.",
        quality_topics=("hold", "setup"),
    ),
    config_param(
        "timing_opt.hold_rc_mode",
        "optimization",
        ("hold_stage", "rc_mode"),
        "global_routing",
        applies="cts,routing",
        choices=("global_routing", "placement"),
        description="Parasitic model used by PlaceOpt hold optimization.",
        quality_topics=("hold",),
    ),
    config_param(
        "timing_opt.global_routing_rc",
        "optimization",
        _HOLD_RC,
        {},
        applies="cts,routing",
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
        "optimization",
        _CORNER,
        "",
        applies="cts,routing",
        description=(
            "Source corner label for the configured placement unit wire RC; "
            "must match the PDK release in use."
        ),
    ),
    config_param(
        "timing_opt.placement_wire_resistance_ohm_per_um",
        "optimization",
        _RESISTANCE,
        0.0,
        applies="cts,routing",
        unit="ohm/um",
        description=(
            "Placement wire resistance in ohm/um for the selected hold-pass parasitic model. "
            "A supplied value must be positive and finite."
        ),
    ),
    config_param(
        "timing_opt.placement_wire_capacitance_pf_per_um",
        "optimization",
        _CAPACITANCE,
        0.0,
        applies="cts,routing",
        unit="pF/um",
        description=(
            "Placement wire capacitance in pF/um for the selected hold-pass parasitic model. "
            "A supplied value must be positive and finite."
        ),
    ),
    config_param(
        "placeopt.sta_backend",
        "optimization",
        ("placeopt", "sta_backend"),
        "auto",
        applies="placement,cts,routing",
        choices=("auto", "opensta", "ista_inc"),
        description=(
            "Incremental STA backend selected for ecc-placeopt runs "
            "('auto' selects 'opensta' when linked, otherwise 'ista_inc')."
        ),
    ),
    config_param(
        "placeopt.auto_captbl",
        "optimization",
        ("placeopt", "auto_captbl"),
        default=False,
        applies="placement,cts,routing",
        description="Auto-discover PDK preRoute CapTables when explicit paths are unset.",
    ),
    config_param(
        "placeopt.early_mode",
        "optimization",
        ("placeopt", "early_mode"),
        "early_res_captbl",
        applies="placement,cts,routing",
        choices=("early_res_captbl", "early_captbl"),
        description="Early-corner RC CapTable mode passed to ecc-placeopt.",
    ),
    config_param(
        "placeopt.allow_rc_fallback",
        "optimization",
        ("placeopt", "allow_rc_fallback"),
        default=False,
        applies="placement,cts,routing",
        description="Allow falling back to techLEF RC when CapTable discovery finds no file.",
    ),
    config_param(
        "placeopt.phase2_engine",
        "optimization",
        ("placeopt", "phase2_engine"),
        "physyn",
        applies="placement",
        choices=("physyn", "abc", "skip", "legacy"),
        description=(
            "Phase-2 midplace physical resynthesis engine for OpenSTA placement runs "
            "('legacy' omits the flag to use the native default)."
        ),
    ),
    config_param(
        "placeopt.phase2_max_cones",
        "optimization",
        ("placeopt", "phase2_max_cones"),
        10,
        applies="placement",
        range=(1, _UINT32_MAX),
        description="Maximum critical timing cones optimized by PlaceOpt Phase-2 resynthesis.",
    ),
    config_param(
        "placeopt.enable_two_tier_hfn",
        "optimization",
        ("placeopt", "enable_two_tier_hfn"),
        default=True,
        applies="placement",
        description="Enable two-tier high-fanout net buffering during PlaceOpt placement.",
    ),
    config_param(
        "placeopt.cone_opt_windows",
        "optimization",
        ("placeopt", "cone_opt_windows"),
        2,
        applies="placement",
        range=(1, None),
        description="Maximum ConeOpt optimization windows during PlaceOpt placement.",
    ),
    config_param(
        "placeopt.cone_opt_area_budget",
        "optimization",
        ("placeopt", "cone_opt_area_budget"),
        0.03,
        applies="placement",
        range=(0.0, 0.25),
        description="Maximum fractional area growth budget for PlaceOpt ConeOpt placement passes.",
    ),
    ParamSchema(
        param="placeopt.dr_mode",
        group="placeopt",
        name="dr_mode",
        type="str",
        default="resident",
        applies="routing",
        description="Detailed-routing execution mode passed to PlaceOpt route_opt_unified.",
        config_target=ConfigTarget(
            config_key="optimization",
            json_path=("placeopt", "dr_mode"),
            to_config=_normalize_dr_mode,
            to_parameter=_normalize_dr_mode,
        ),
        choices=("resident", "fresh", "verified-native-gr", "verified_native_gr"),
    ),
    config_param(
        "placeopt.enable_wcl_setup_guard",
        "optimization",
        ("placeopt", "enable_wcl_setup_guard"),
        default=True,
        applies="routing",
        description=(
            "Enable WCL cold-corner post-GR setup guard during PlaceOpt OpenSTA routing "
            "when primary setup corner is MAX."
        ),
    ),
)
