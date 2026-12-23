"""Public parameters for the ECC Sizer timing-optimization step."""

from .common import config_param

SCHEMAS = (
    config_param(
        "timing_opt.vt_suffixes",
        "sizer",
        ("vt_suffixes",),
        [],
        applies="timing_optimization",
        description="Ordered VT cell-name suffixes, slow to fast, for the Sizer hold-only pass.",
        quality_topics=("hold",),
    ),
    config_param(
        "timing_opt.setup_global_routing_rc",
        "sizer",
        ("setup_stage", "global_routing_rc"),
        {},
        applies="timing_optimization",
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
        applies="timing_optimization",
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
        applies="timing_optimization",
        choices=("global_routing", "placement"),
        description="Parasitic model used by the Sizer hold-only pass.",
        quality_topics=("hold",),
    ),
    config_param(
        "timing_opt.global_routing_rc",
        "sizer",
        ("hold_stage", "global_routing_rc"),
        {},
        applies="timing_optimization",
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
        ("hold_stage", "placement_wire_rc", "corner"),
        "",
        applies="timing_optimization",
        description=(
            "Source corner label for the configured placement unit wire RC; "
            "must match the PDK release in use."
        ),
    ),
    config_param(
        "timing_opt.placement_wire_resistance_ohm_per_um",
        "sizer",
        ("hold_stage", "placement_wire_rc", "resistance_ohm_per_um"),
        0.0,
        applies="timing_optimization",
        unit="ohm/um",
        description=(
            "Placement wire resistance in ohm/um for the selected hold-pass parasitic model."
        ),
    ),
    config_param(
        "timing_opt.placement_wire_capacitance_pf_per_um",
        "sizer",
        ("hold_stage", "placement_wire_rc", "capacitance_pf_per_um"),
        0.0,
        applies="timing_optimization",
        unit="pF/um",
        description=(
            "Placement wire capacitance in pF/um for the selected hold-pass parasitic model."
        ),
    ),
)
