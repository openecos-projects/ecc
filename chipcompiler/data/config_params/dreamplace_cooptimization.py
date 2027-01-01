"""Public parameters for timing/routability placement and timing-optimization windows."""

from .common import config_param

SCHEMAS = (
    config_param(
        "place.timing_sizing_action",
        "placeopt",
        ("timing_sizing_action",),
        "quad",
        applies="placement",
        step_scoped=True,
        choices=("up", "down", "quad"),
        description=(
            "action family for placement sizing windows and diff_opt sizing: "
            "up | down | quad; explicit diff_sizing phase masks take precedence"
        ),
    ),
    config_param(
        "place.stop_overflow",
        "placeopt",
        ("stop_overflow",),
        0.1,
        applies="placement",
        step_scoped=True,
        description="stopping criteria, consider stop when the overflow reaches to a ratio",
    ),
    config_param(
        "place.overflow_reference_mode",
        "placeopt",
        ("overflow_reference_mode",),
        "initial",
        applies="placement",
        step_scoped=True,
        choices=("initial", "ordinary"),
        description=(
            "overflow normalization mode, initial freezes GP-entry area; ordinary preserves "
            "existing area publication behavior, using published native-plus-virtual movable "
            "area when available, otherwise PlaceDB movable area; excludes fillers"
        ),
    ),
    config_param(
        "place.timing_placement_carrier",
        "placeopt",
        ("timing_placement_carrier",),
        "star_pin_pair",
        applies="placement",
        step_scoped=True,
        choices=("direct_loss", "star_pin_pair", "pin2pin", "gradient_net_weight"),
        description=(
            "coordinate timing method; explicit direct_loss, star_pin_pair, or pin2pin "
            "selects mutually exclusive GP controls; "
            "gradient_net_weight retains gradient projection"
        ),
    ),
    config_param(
        "place.timing_topology_refresh_interval",
        "placeopt",
        ("timing_topology_refresh_interval",),
        15,
        applies="placement",
        step_scoped=True,
        description="GP steps between full timing topology refreshes",
    ),
    config_param(
        "place.timing_topology_enable_overflow_threshold",
        "placeopt",
        ("timing_topology_enable_overflow_threshold",),
        0.35,
        applies="placement",
        step_scoped=True,
        description="density overflow below which timing topology updates activate",
    ),
    config_param(
        "place.timing_objective_lane",
        "placeopt",
        ("timing_objective_lane",),
        "timing_only",
        applies="placement",
        step_scoped=True,
        description="timing objective terms, timing_only | timing_slew_cap",
    ),
    config_param(
        "place.timing_grad_balance_target_ratio",
        "placeopt",
        ("timing_grad_balance_target_ratio",),
        0.01,
        applies="placement",
        step_scoped=True,
        description=(
            "initial target ratio rho between weighted timing-gradient and wirelength-gradient "
            "L1 norms; 0 disables automatic timing-gradient balancing"
        ),
    ),
    config_param(
        "place.timing_grad_balance_reset_on_restart",
        "placeopt",
        ("timing_grad_balance_reset_on_restart",),
        0,
        applies="placement",
        step_scoped=True,
        description=(
            "reset and reinitialize the timing-gradient balance weight after "
            "each inflation/GP restart; 0 preserves the current weight"
        ),
    ),
    config_param(
        "place.timing_aggregation_mode",
        "placeopt",
        ("timing_aggregation_mode",),
        "smooth",
        applies="placement",
        step_scoped=True,
        choices=("hard", "smooth"),
        description=(
            "AAT/RAT aggregation: hard max/min or smooth LSE; "
            "endpoint WNS/TNS retain hard reductions"
        ),
    ),
    config_param(
        "place.timing_aggregation_tau_ps",
        "placeopt",
        ("timing_aggregation_tau_ps",),
        2.0,
        applies="placement",
        step_scoped=True,
        description=(
            "positive LSE temperature in ps for smooth AAT/RAT aggregation; "
            "smaller values approach hard max/min"
        ),
    ),
    config_param(
        "place.timing_metric_scope",
        "placeopt",
        ("timing_metric_scope",),
        "setup_plus_recovery",
        applies="placement",
        step_scoped=True,
        choices=("setup_only", "setup_plus_recovery"),
        description=(
            "max timing checks used by placement WNS/TNS: setup_only or setup_plus_recovery"
        ),
    ),
    config_param(
        "place.placement_sizing_mode",
        "placeopt",
        ("placement_sizing_mode",),
        "place_only",
        applies="placement",
        step_scoped=True,
        description="placement optimization lane, place_only | size_only | joint",
    ),
    config_param(
        "place.openroad_vt_suffixes",
        "placeopt",
        ("openroad_vt_suffixes",),
        [],
        applies="placement",
        step_scoped=True,
        description="OpenROAD VT suffixes used to classify equivalent Liberty cells",
    ),
    config_param(
        "place.routability_opt_flag",
        "placeopt",
        ("routability_opt_flag",),
        1,
        applies="placement",
        step_scoped=True,
        description="whether enable routability optimization",
    ),
    config_param(
        "place.l_shape_routability_flag",
        "placeopt",
        ("l_shape_routability_flag",),
        1,
        applies="placement",
        step_scoped=True,
        description="whether enable L-shape routability optimization",
    ),
    config_param(
        "place.l_direction_use_gpugr",
        "placeopt",
        ("l_direction_use_gpugr",),
        0,
        applies="placement",
        step_scoped=True,
        description=(
            "whether use Xplace gpugr route entries instead of iRT EGR guide to resolve "
            "L directions"
        ),
    ),
    config_param(
        "place.l_shape_use_ggr_topology",
        "placeopt",
        ("l_shape_use_ggr_topology",),
        0,
        applies="placement",
        step_scoped=True,
        description=(
            "whether use GGR-exported L-shape topology pack instead of diff-side FLUTE "
            "refresh for L-shape routability"
        ),
    ),
    config_param(
        "place.l_shape_capacity_al_enable",
        "placeopt",
        ("l_shape_capacity_al_enable",),
        0,
        applies="placement",
        step_scoped=True,
        description=(
            "whether use per-routing-bin AL multiplier memory as the hard-GGR L-shape "
            "capacity-pressure source"
        ),
    ),
    config_param(
        "place.l_shape_overflow_threshold",
        "placeopt",
        ("l_shape_overflow_threshold",),
        0.3,
        applies="placement",
        step_scoped=True,
        description=(
            "placement overflow threshold below which disabled L-shape diff/routability "
            "force is allowed to start or re-enable"
        ),
    ),
    config_param(
        "place.adjust_gpugr_area_flag",
        "placeopt",
        ("adjust_gpugr_area_flag",),
        1,
        applies="placement",
        step_scoped=True,
        description="whether use Xplace gpugr overflow map to guide area adjustment",
    ),
    config_param(
        "place.enhanced_inflation_flag",
        "placeopt",
        ("enhanced_inflation_flag",),
        0,
        applies="placement",
        step_scoped=True,
        description="whether enable the enhanced outer-loop inflation controller skeleton",
    ),
    config_param(
        "place.inflation_filler_consumption_mode",
        "placeopt",
        ("inflation_filler_consumption_mode",),
        "filler_first",
        applies="placement",
        step_scoped=True,
        choices=("filler_first", "proportional", "capacity_only"),
        description=(
            "how routability inflation consumes filler: filler_first subtracts "
            "the inflation area from filler before raising target density, "
            "proportional shrinks filler and non-filler whitespace together, "
            "capacity_only preserves the legacy limit-only shrink"
        ),
    ),
    config_param(
        "place.inflation_density_weight_scale",
        "placeopt",
        ("inflation_density_weight_scale",),
        0.1,
        applies="placement",
        step_scoped=True,
        description=(
            "positive scale for the Xplace-style density-weight restart ratio after "
            "inflation; the default 0.1 reproduces the historical DreamPlace "
            "post-restart scale, 1.0 uses the normalized gradient ratio directly, "
            "and smaller values (e.g. 0.001) keep the restarted density force softer"
        ),
    ),
    config_param(
        "place.enhanced_inflation_replay_best_round_flag",
        "placeopt",
        ("enhanced_inflation_replay_best_round_flag",),
        0,
        applies="placement",
        step_scoped=True,
        description=(
            "whether replay the best recorded enhanced inflation round after rolling "
            "back inflated geometry"
        ),
    ),
    config_param(
        "place.legalize_before_each_inflation_flag",
        "placeopt",
        ("legalize_before_each_inflation_flag",),
        0,
        applies="placement",
        step_scoped=True,
        description=(
            "whether each ordinary inflation round waits for stop_overflow, legalizes "
            "physical cell geometry, runs congestion estimation, and then reapplies "
            "cumulative inflation before area adjustment"
        ),
    ),
    config_param(
        "place.gpugr_backend",
        "placeopt",
        ("gpugr_backend",),
        "auto",
        applies="placement",
        step_scoped=True,
        description=(
            "GGR backend selection: auto chooses cuda when available and cpu_pr_mt "
            "otherwise; cuda requires a CUDA-capable gpugr build; cpu_pr is explicit "
            "serial diagnostic pattern routing; cpu_pr_mt is deterministic parallel CPU "
            "pattern routing; cpu_pr_maze is opt-in CPU pattern plus maze RRR; "
            "CPU pattern backends use num_threads as their requested worker count"
        ),
    ),
    config_param(
        "place.gpugr_bottom_routing_layer",
        "placeopt",
        ("gpugr_bottom_routing_layer",),
        "",
        applies="placement",
        step_scoped=True,
        description=(
            "inclusive bottom routing-layer name passed to GPUGR; "
            "empty uses the first LEF routing layer"
        ),
    ),
    config_param(
        "place.gpugr_top_routing_layer",
        "placeopt",
        ("gpugr_top_routing_layer",),
        "",
        applies="placement",
        step_scoped=True,
        description=(
            "inclusive top routing-layer name passed to GPUGR; "
            "empty uses the last LEF routing layer"
        ),
    ),
    config_param(
        "place.gpugr_area_adjust_congestion_mode",
        "placeopt",
        ("gpugr_area_adjust_congestion_mode",),
        "max_hv",
        applies="placement",
        step_scoped=True,
        description=(
            "congestion signal used by GPUGR area inflation: union, direction-sensitive "
            "max_hv, or direction-sensitive max_hv_effective using routed wire plus via "
            "demand over nominal capacity minus fixed and movable obstacle usage"
        ),
    ),
    config_param(
        "place.gpugr_final_eval_flag",
        "placeopt",
        ("gpugr_final_eval_flag",),
        0,
        applies="placement",
        step_scoped=True,
        description=(
            "whether run a final gpugr evaluation after placement finishes, similar to "
            "Xplace final_route_eval"
        ),
    ),
    config_param(
        "place.gpugr_final_eval_rrr_iters",
        "placeopt",
        ("gpugr_final_eval_rrr_iters",),
        1,
        applies="placement",
        step_scoped=True,
        description="rrrIters passed to gpugr final evaluation",
    ),
    config_param(
        "place.timing_opt_enabled",
        "placeopt",
        ("timing_opt_enabled",),
        1,
        applies="placement",
        step_scoped=True,
        description="run the electrical timing-optimization windows during placement",
    ),
    config_param(
        "place.timing_opt_buffering_enabled",
        "placeopt",
        ("timing_opt_buffering_enabled",),
        1,
        applies="placement",
        step_scoped=True,
        description="enable segment buffering in electrical timing-optimization windows",
    ),
    config_param(
        "place.timing_opt_max_windows",
        "placeopt",
        ("timing_opt_max_windows",),
        5,
        applies="placement",
        step_scoped=True,
        range=(1, 5),
        description="maximum timing-optimization windows in one placement run, up to five",
    ),
    config_param(
        "place.timing_opt_overflow_milestones",
        "placeopt",
        ("timing_opt_overflow_milestones",),
        [],
        type="list[float]",
        applies="placement",
        step_scoped=True,
        description=(
            "descending one-shot overflow thresholds for timing-optimization windows; "
            "empty uses inflation-triggered windows"
        ),
    ),
    config_param(
        "place.timing_opt_sizing_rounds",
        "placeopt",
        ("timing_opt_sizing_rounds",),
        10,
        applies="placement",
        step_scoped=True,
        range=(1, 10),
        description="maximum discrete size/VT rounds in each timing-optimization window, up to ten",
    ),
    config_param(
        "place.timing_opt_buffering_rounds",
        "placeopt",
        ("timing_opt_buffering_rounds",),
        3,
        range=(1, 10),
        applies="placement",
        step_scoped=True,
        description="maximum incremental buffering rounds in each timing-optimization window",
    ),
    config_param(
        "place.timing_coeff_growth_factor",
        "placeopt",
        ("timing_coeff_growth_factor",),
        1.0,
        applies="placement",
        step_scoped=True,
        description=(
            "positive finite multiplier applied to WNS/TNS coefficients at each GP "
            "density-weight update; 1 disables growth; size_only skips this schedule"
        ),
    ),
    config_param(
        "place.timing_opt_coefficients",
        "placeopt",
        ("timing_opt_coefficients",),
        {"mode": "fixed", "wns": 500.0, "tns": 5.0, "cap": 1.0, "slew": 1.0},
        applies="placement",
        step_scoped=True,
        description=(
            "GP sizing-window coefficient policy: mode=inherit uses live placement values; "
            "mode=fixed requires wns, tns, slew and cap during S rounds only, "
            "with outer timing weight 1; placement weights are restored on exit"
        ),
    ),
    config_param(
        "place.discrete_gradient_topk_shared_budget_percent",
        "placeopt",
        ("discrete_gradient_topk_shared_budget_percent",),
        1.0,
        applies="placement",
        step_scoped=True,
        description="percentage of sizeable cells sharing one size/VT action budget",
    ),
    config_param(
        "place.buffering_mode",
        "placeopt",
        ("buffering_mode",),
        "candidate",
        applies="placement",
        step_scoped=True,
        description="buffering representation, segment | candidate",
    ),
    config_param(
        "place.buffering_segment_strategy",
        "placeopt",
        ("buffering_segment_strategy",),
        "continuous",
        applies="placement",
        step_scoped=True,
        description="segment count optimization strategy, continuous | discrete_net_gradient",
    ),
    config_param(
        "place.buffering_segment_count_z_init",
        "placeopt",
        ("buffering_segment_count_z_init",),
        0.1,
        applies="placement",
        step_scoped=True,
        description="initial relaxed repeater count on each segment",
    ),
    config_param(
        "place.buffering_fixed_bsu_index",
        "placeopt",
        ("buffering_fixed_bsu_index",),
        None,
        applies="placement",
        step_scoped=True,
        description="optional fixed buffer index resolved from the legal buffer table",
        type="int",
    ),
    config_param(
        "place.buffering_max_repeaters_per_segment",
        "placeopt",
        ("buffering_max_repeaters_per_segment",),
        3,
        applies="placement",
        step_scoped=True,
        description="maximum accepted repeaters on one segment",
    ),
    config_param(
        "place.buffering_route_b_selection_fraction",
        "placeopt",
        ("buffering_route_b_selection_fraction",),
        0.001,
        applies="placement",
        step_scoped=True,
        description="fraction of segment candidates selected in one discrete buffering batch",
    ),
    config_param(
        "place.buffering_segment_transfer_backend",
        "placeopt",
        ("buffering_segment_transfer_backend",),
        "segment_transfer_native",
        applies="placement",
        step_scoped=True,
        description="native segment timing transfer implementation",
    ),
    config_param(
        "place.buffering_segment_live_geometry",
        "placeopt",
        ("buffering_segment_live_geometry",),
        1,
        applies="placement",
        step_scoped=True,
        description="update buffered segment timing from current placement geometry",
    ),
    config_param(
        "place.buffering_segment_integer_projection_interval",
        "placeopt",
        ("buffering_segment_integer_projection_interval",),
        0,
        applies="placement",
        step_scoped=True,
        description=(
            "GP steps between integer buffer projection calls; 0 disables periodic projection"
        ),
    ),
    config_param(
        "place.buffering_segment_integer_projection_start_step",
        "placeopt",
        ("buffering_segment_integer_projection_start_step",),
        0,
        applies="placement",
        step_scoped=True,
        description="first GP step eligible for periodic buffer projection",
    ),
    config_param(
        "place.buffering_segment_integer_projection_project_bsu",
        "placeopt",
        ("buffering_segment_integer_projection_project_bsu",),
        0,
        applies="placement",
        step_scoped=True,
        description="project buffer master indices together with integer repeater counts",
    ),
    config_param(
        "place.buffering_discrete_count_proximal_lambda",
        "placeopt",
        ("buffering_discrete_count_proximal_lambda",),
        0.0,
        applies="placement",
        step_scoped=True,
        description="proximal penalty coefficient for discrete repeater count changes",
    ),
    config_param(
        "place.relaxed_buffer_timing_integration_mode",
        "placeopt",
        ("relaxed_buffer_timing_integration_mode",),
        "dynamic_net_provider",
        applies="placement",
        step_scoped=True,
        description="virtual buffer timing integration provider",
    ),
    config_param(
        "place.joint_segment_virtual_density_enabled",
        "placeopt",
        ("joint_segment_virtual_density_enabled",),
        0,
        applies="placement",
        step_scoped=True,
        description="include persistent virtual buffer footprints in placement density",
    ),
    config_param(
        "place.buffering_segment_projection_min_z_to_insert",
        "placeopt",
        ("buffering_segment_projection_min_z_to_insert",),
        0.5,
        applies="placement",
        step_scoped=True,
        description="minimum relaxed repeater count eligible for physical insertion",
    ),
    config_param(
        "place.buffering_continuous_relaxed_optimization",
        "placeopt",
        ("buffering_continuous_relaxed_optimization",),
        default=False,
        applies="placement",
        step_scoped=True,
        description="enable continuous relaxed buffer optimization",
    ),
    config_param(
        "place.buffering_segment_count_tns_gradient",
        "placeopt",
        ("buffering_segment_count_tns_gradient",),
        default=False,
        applies="placement",
        step_scoped=True,
        description="enable TNS gradients with respect to segment repeater counts",
    ),
    config_param(
        "place.timing_obj_profile",
        "placeopt",
        ("timing_obj_profile",),
        0,
        applies="placement",
        step_scoped=True,
        description="enable timing objective performance counters",
    ),
    config_param(
        "place.timing_obj_profile_interval",
        "placeopt",
        ("timing_obj_profile_interval",),
        100,
        applies="placement",
        step_scoped=True,
        description="steps between timing objective performance summaries",
    ),
    config_param(
        "place.l_shape_grad_target_ratio",
        "placeopt",
        ("l_shape_grad_target_ratio",),
        0.2,
        applies="placement",
        step_scoped=True,
        description=(
            "target ratio between raw L-shape gradient norm and raw wirelength "
            "gradient norm before the shared preconditioner; the printed L-shape "
            "ratio uses this same definition"
        ),
    ),
    config_param(
        "place.l_shape_grad_target_ratio_max",
        "placeopt",
        ("l_shape_grad_target_ratio_max",),
        0.2,
        applies="placement",
        step_scoped=True,
        description="maximum adaptive routability gradient target ratio",
    ),
    config_param(
        "place.l_shape_weight_max_multiplier",
        "placeopt",
        ("l_shape_weight_max_multiplier",),
        10.0,
        applies="placement",
        step_scoped=True,
        description=(
            "maximum adaptive L-shape weight as a multiple of the first "
            "calibrated weight in each calibration epoch; 0 disables the "
            "relative cap"
        ),
    ),
    config_param(
        "place.l_shape_update_interval",
        "placeopt",
        ("l_shape_update_interval",),
        30,
        applies="placement",
        step_scoped=True,
        description=(
            "number of global-placement iterations between L-shape topology and direction refreshes"
        ),
    ),
)
