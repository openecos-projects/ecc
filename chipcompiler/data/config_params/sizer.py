"""Public parameters for the ECC Sizer timing-optimization step."""

from .common import config_param

SCHEMAS = (
    config_param(
        "preplace.mode",
        "sizer",
        ("preplace_mode",),
        "remove_buffers",
        applies="preplace",
        choices=("preplace", "remove_buffers"),
        description=(
            "Pre-placement Sizer mode: 'remove_buffers' (default) strips synthesis buffers so "
            "placement and midplace rebuild spatially clustered trees; 'preplace' runs zero-wire "
            "buffer/sizing repair."
        ),
    ),
    config_param(
        "timing_opt.post_setup_timing_dp",
        "sizer",
        ("post_setup_timing_dp",),
        default=False,
        applies="timing_optimization",
        description=(
            "Run DreamPlace timing-driven detailed placement between Setup Sizer and "
            "Hold Sizer (or after Setup when no hold pass runs). Disabled by default "
            "because Setup Sizer outputs a verified legal placement."
        ),
    ),
    config_param(
        "timing_opt.gr_engine",
        "sizer",
        ("gr_engine",),
        "ecc",
        applies="timing_optimization",
        choices=("ecc", "openroad"),
        description=(
            "Global-routing engine used to supply 3D route parasitics to timing_optimization: "
            "'ecc' runs ECC 3D early global routing (~5s) to match downstream routing detours "
            "(falling back to OpenROAD GR if unavailable); 'openroad' uses internal GR."
        ),
    ),
    config_param(
        "timing_opt.setup_global_routing_rc",
        "sizer",
        ("setup_stage", "global_routing_rc"),
        {},
        applies="timing_optimization",
        description=(
            "Calibrated per-layer and via RC written to setup.rc_file (and the typ/max "
            "corner of hold.rc_file) to match post-route 3D coupling capacitance. Values "
            "use ohm/um, pF/um and ohm."
        ),
        type="json",
    ),
    config_param(
        "timing_opt.vt_suffixes",
        "sizer",
        ("vt_suffixes",),
        [],
        applies="timing_optimization",
        description="Ordered VT cell-name suffixes, slow to fast, for the Sizer hold-only pass.",
    ),
    config_param(
        "timing_opt.hold_margin",
        "sizer",
        ("hold_stage", "hold_margin"),
        0.05,
        applies="timing_optimization",
        description="Additional hold slack margin in ns for the Sizer hold-only pass.",
    ),
    config_param(
        "timing_opt.hold_rc_mode",
        "sizer",
        ("hold_stage", "rc_mode"),
        "global_routing",
        applies="timing_optimization",
        choices=("global_routing", "placement"),
        description="Parasitic model used by the Sizer hold-only pass.",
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
        description=(
            "Placement wire capacitance in pF/um for the selected hold-pass parasitic model."
        ),
    ),
)
