"""Audited PlaceOpt inputs shared by capability checks, publication and analysis."""

from typing import NamedTuple


class PlaceOptOption(NamedTuple):
    param: str
    cli_flag: str
    effective_field: str
    config_key: str
    json_path: tuple[str, ...]


PLACEOPT_OPTIONS = (
    PlaceOptOption(
        "timing_opt.hold_margin",
        "--hold-margin",
        "hold_margin_effective_ns",
        "optimization",
        ("hold_stage", "hold_margin"),
    ),
    PlaceOptOption(
        "route.bottom_layer",
        "--min-route-layer",
        "gpugr_bottom_routing_layer",
        "routing",
        ("RT", "-bottom_routing_layer"),
    ),
    PlaceOptOption(
        "route.top_layer",
        "--max-route-layer",
        "gpugr_top_routing_layer",
        "routing",
        ("RT", "-top_routing_layer"),
    ),
    PlaceOptOption(
        "place.target_density", "--set", "target_density", "placeopt", ("target_density",)
    ),
    *(
        PlaceOptOption(f"placeopt.{field}", flag, field, "optimization", ("placeopt", field))
        for field, flag in (
            ("phase2_engine", "--phase2-engine"),
            ("phase2_max_cones", "--phase2-max-cones"),
            ("enable_two_tier_hfn", "--enable-two-tier-hfn"),
            ("cone_opt_windows", "--cone-opt-windows"),
            ("cone_opt_area_budget", "--cone-opt-area-budget"),
            ("dr_mode", "--dr-mode"),
            ("enable_wcl_setup_guard", "--post-gr-setup-lib"),
        )
    ),
)
