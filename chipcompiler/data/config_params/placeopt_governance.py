"""5-class PlaceOpt governance over all 215 legacy place/legalization/timing_opt parameters.

Every legacy parameter declared across ``place.*`` (201), ``legalization.*`` (6),
and ``timing_opt.*`` (8) is assigned to exactly one governance class:

- ``native``: consumed directly by ``ecc-placeopt``'s placement JSON loader.
- ``translated``: semantically mapped to ``ecc-placeopt`` CLI flags or
  ``optimization.json`` (including explicit ``--set target_density=<val>``).
- ``profile_only``: governed by the active PlaceOpt unified flow profile.
- ``legacy_only``: owned solely by retired standalone steps (``diff_opt``,
  ``diff_sizing``); readable in historical workspaces, rejected when explicitly
  passed to a PlaceOpt run.
- ``unsupported``: has no native or semantic equivalent in ``ecc-placeopt``;
  fails clearly when explicitly set by the user.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

GovernanceClass = Literal["native", "translated", "profile_only", "legacy_only", "unsupported"]

GOVERNANCE_CLASSES: Final[frozenset[str]] = frozenset(
    {"native", "translated", "profile_only", "legacy_only", "unsupported"}
)


@dataclass(frozen=True, slots=True)
class ParamGovernance:
    """Governance record for one legacy parameter under ``ecc-placeopt``."""

    param: str
    governance_class: GovernanceClass
    target: str = ""
    reason: str = ""
    cli_flag: str = ""


_TRANSLATED_PLACE: Final[dict[str, tuple[str, str, str]]] = {
    "place.target_density": (
        "placement.json + --set target_density=<val>",
        "Forwarded explicitly via --set so S4 Mainline never overrides user target_density",
        "--set",
    ),
    "place.gpugr_bottom_routing_layer": (
        "placement.json + --min-route-layer",
        "Forwarded to both placement config and PlaceOpt CLI routing layer bound",
        "--min-route-layer",
    ),
    "place.gpugr_top_routing_layer": (
        "placement.json + --max-route-layer",
        "Forwarded to both placement config and PlaceOpt CLI routing layer bound",
        "--max-route-layer",
    ),
    "place.openroad_vt_suffixes": (
        "optimization.json:vt_suffixes",
        "Translated into ordered VT suffix preferences for PlaceOpt optimization",
        "",
    ),
}

_PROFILE_ONLY_PLACE: Final[dict[str, str]] = {
    "place.place_io_engine": (
        "PlaceOpt uses native iDB/iECO I/O; OpenROAD Python bridge is retired"
    ),
    "place.detailed_place_engine": (
        "PlaceOpt uses built-in ABCDPlace/Timing DP inside unified flow"
    ),
    "place.flow_kind": (
        "PlaceOpt selects unified stage intervals via --mode/--resume-from/--stop-after"
    ),
    "place.joint_quality_profile": "PlaceOpt unified quality profile is selected by flow mode",
}

_LEGACY_ONLY_PLACE: Final[dict[str, str]] = {
    "place.diff_sizing_continuous_steps": "Standalone diff_sizing step was folded into placement",
    "place.diff_sizing_terminal_gr_sta_enabled": (
        "Standalone diff_sizing step was folded into placement"
    ),
    "place.diff_sizing_coefficients": "Standalone diff_sizing step was folded into placement",
    "place.diff_sizing_timing_rc_mode": "Standalone diff_sizing step was folded into placement",
    "place.diff_sizing_spef_input": (
        "Standalone diff_sizing SPEF ECO is not part of standard placement"
    ),
    "place.diff_sizing_spef_coupling_cap_scale": "Standalone diff_sizing SPEF ECO was retired",
    "place.diff_sizing_spef_reconcile_lumped_cap": "Standalone diff_sizing SPEF ECO was retired",
    "place.diff_sizing_optimization_flows": "Standalone diff_sizing step was folded into placement",
    "place.timing_action_score_objective": "Standalone diff_sizing action objective was retired",
    "place.diff_optimization_mode": "Standalone diff_opt step was retired in favor of ConeOpt",
    "place.diff_optimization_flows": "Standalone diff_opt step was retired in favor of ConeOpt",
}

_UNSUPPORTED_PLACE: Final[dict[str, str]] = {
    "place.buffering_continuous_steps": (
        "Legacy DreamPlace PyTorch buffering knob has no PlaceOpt parser"
    ),
    "place.buffering_segment_count_timing_backend": (
        "Legacy PyTorch autograd buffering backend was retired"
    ),
    "place.detailed_place_command": (
        "External detailed placement shell command is unsupported in PlaceOpt"
    ),
    "place.discrete_gradient_topk_up_percent": (
        "Legacy PyTorch discrete gradient knob is unsupported"
    ),
    "place.discrete_gradient_topk_vt_percent": (
        "Legacy PyTorch discrete gradient knob is unsupported"
    ),
    "place.joint_buffer_commit_period": (
        "Legacy PyTorch joint buffering loop was replaced by ConeOpt"
    ),
    "place.joint_buffer_outer_iterations": (
        "Legacy PyTorch joint buffering loop was replaced by ConeOpt"
    ),
    "place.dump_global_place_solution_flag": (
        "Python pickle GP dumps are unsupported in native C++ PlaceOpt"
    ),
    "place.dump_legalize_solution_flag": (
        "Python pickle legalization dumps are unsupported in PlaceOpt"
    ),
    "place.macro_overlap_mult_weight": "Not parsed by ecc-placeopt config_loader",
    "place.macro_overlap_weight": "Not parsed by ecc-placeopt config_loader",
    "place.pin_stretch_ratio": "Not parsed by ecc-placeopt config_loader",
    "place.rc_tcl": "Use PDK CapTables or optimization.json RC tables instead of legacy rc_tcl",
    "place.sort_nets_by_degree": "Not parsed by ecc-placeopt config_loader",
    "place.start_iter": "Not parsed by ecc-placeopt config_loader",
    "place.unit_horizontal_capacity": "3D ExactEgr derives capacities directly from LEF/tracks",
    "place.unit_vertical_capacity": "3D ExactEgr derives capacities directly from LEF/tracks",
    "place.enhanced_inflation_replay_best_round_flag": "Not parsed by ecc-placeopt config_loader",
    "place.gpugr_final_eval_rrr_iters": "Not parsed by ecc-placeopt config_loader",
    "place.buffering_fixed_bsu_index": "Legacy segment buffering index is unsupported in PlaceOpt",
    "place.buffering_segment_transfer_backend": "Legacy segment transfer backend is unsupported",
    "place.buffering_segment_integer_projection_interval": (
        "Legacy segment projection knob is unsupported"
    ),
    "place.buffering_segment_integer_projection_start_step": (
        "Legacy segment projection knob is unsupported"
    ),
    "place.buffering_segment_integer_projection_project_bsu": (
        "Legacy segment projection knob is unsupported"
    ),
    "place.buffering_discrete_count_proximal_lambda": (
        "Legacy segment buffering proximal lambda is unsupported"
    ),
    "place.relaxed_buffer_timing_integration_mode": (
        "Legacy relaxed buffer integration mode is unsupported"
    ),
    "place.timing_obj_profile_interval": "Not parsed by ecc-placeopt config_loader",
    "place.joint_alternating_outer_rounds": (
        "Legacy joint alternating loop was replaced by PlaceOpt unified flow"
    ),
    "place.joint_alternating_sizing_rounds": (
        "Legacy joint alternating loop was replaced by PlaceOpt unified flow"
    ),
    "place.joint_alternating_sizing_shared_budget_percent": (
        "Legacy joint alternating budget is unsupported"
    ),
    "place.joint_alternating_buffering_rounds": (
        "Legacy joint alternating loop was replaced by PlaceOpt unified flow"
    ),
    "place.joint_alternating_buffering_selection_fraction": (
        "Legacy joint alternating selection is unsupported"
    ),
    "place.joint_alternating_buffer_commit_policy": (
        "Legacy joint alternating commit policy is unsupported"
    ),
}

_TRANSLATED_LEGALIZATION: Final[dict[str, tuple[str, str]]] = {
    "legalization.cell_padding_sites": (
        "optimization.json:cts_legalization.cell_padding_sites",
        "Scoped to CTS post-CTS legalization policy (never injected into placement)",
    ),
    "legalization.single_side_cell_padding_flag": (
        "optimization.json:cts_legalization.single_side_cell_padding_flag",
        "Scoped to CTS post-CTS legalization policy",
    ),
    "legalization.bndry_padding_x": (
        "optimization.json:cts_legalization.bndry_padding_x",
        "Scoped to CTS post-CTS legalization policy",
    ),
    "legalization.bndry_padding_y": (
        "optimization.json:cts_legalization.bndry_padding_y",
        "Scoped to CTS post-CTS legalization policy",
    ),
    "legalization.num_threads": (
        "optimization.json:cts_legalization.num_threads",
        "Scoped to CTS post-CTS thread budget",
    ),
    "legalization.deterministic_flag": (
        "optimization.json:cts_legalization.deterministic_flag",
        "Scoped to CTS post-CTS determinism flag",
    ),
}

_TRANSLATED_TIMING_OPT: Final[dict[str, tuple[str, str, str]]] = {
    "timing_opt.vt_suffixes": (
        "optimization.json:vt_suffixes",
        "Ordered VT suffixes passed via optimization/sizer config",
        "--sizer-config",
    ),
    "timing_opt.setup_global_routing_rc": (
        "optimization.json:setup_stage.global_routing_rc",
        "Setup GR RC fallback table (used when 3D CapTable is not selected)",
        "--sizer-config",
    ),
    "timing_opt.hold_margin": (
        "optimization.json:hold_stage.hold_margin + --hold-margin",
        "Forwarded in ns to PlaceOpt CTS/routing hold closure (recorded in telemetry)",
        "--hold-margin",
    ),
    "timing_opt.hold_rc_mode": (
        "optimization.json:hold_stage.rc_mode",
        "Translated to PlaceOpt --timing-rc-mode / RC provenance",
        "--timing-rc-mode",
    ),
    "timing_opt.global_routing_rc": (
        "optimization.json:hold_stage.global_routing_rc",
        "Hold GR RC fallback table when 3D CapTable is absent",
        "--sizer-config",
    ),
    "timing_opt.placement_wire_rc_corner": (
        "optimization.json:hold_stage.placement_wire_rc.corner",
        "Placement wire RC corner label recorded in RC provenance",
        "--sizer-config",
    ),
    "timing_opt.placement_wire_resistance_ohm_per_um": (
        "optimization.json:hold_stage.placement_wire_rc.resistance_ohm_per_um",
        "Converted ohm/um -> ohm/m (x1e6) for native placement RC",
        "--sizer-config",
    ),
    "timing_opt.placement_wire_capacitance_pf_per_um": (
        "optimization.json:hold_stage.placement_wire_rc.capacitance_pf_per_um",
        "Converted pF/um -> F/m (x1e-6) for native placement RC",
        "--sizer-config",
    ),
}


def build_legacy_governance(all_legacy_params: tuple[str, ...]) -> dict[str, ParamGovernance]:
    """Build the exhaustive 5-class governance table over all 215 legacy parameters."""
    table: dict[str, ParamGovernance] = {}
    for param in all_legacy_params:
        if param in _TRANSLATED_PLACE:
            target, reason, cli_flag = _TRANSLATED_PLACE[param]
            table[param] = ParamGovernance(param, "translated", target, reason, cli_flag)
        elif param in _PROFILE_ONLY_PLACE:
            table[param] = ParamGovernance(
                param, "profile_only", "profile", _PROFILE_ONLY_PLACE[param]
            )
        elif param in _LEGACY_ONLY_PLACE:
            table[param] = ParamGovernance(
                param, "legacy_only", "retired", _LEGACY_ONLY_PLACE[param]
            )
        elif param in _UNSUPPORTED_PLACE:
            table[param] = ParamGovernance(param, "unsupported", "none", _UNSUPPORTED_PLACE[param])
        elif param in _TRANSLATED_LEGALIZATION:
            target, reason = _TRANSLATED_LEGALIZATION[param]
            table[param] = ParamGovernance(param, "translated", target, reason)
        elif param in _TRANSLATED_TIMING_OPT:
            target, reason, cli_flag = _TRANSLATED_TIMING_OPT[param]
            table[param] = ParamGovernance(param, "translated", target, reason, cli_flag)
        else:
            key = param.split(".", 1)[-1]
            table[param] = ParamGovernance(
                param,
                "native",
                f"placement.json:{key}",
                "Passed directly to ecc-placeopt placement JSON",
            )
    return table


def _all_declared_legacy_params() -> tuple[str, ...]:
    from .dreamplace import SCHEMAS as DP_BASE
    from .dreamplace_buffering import SCHEMAS as DP_BUF
    from .dreamplace_cooptimization import SCHEMAS as DP_COOPT
    from .dreamplace_legalization import SCHEMAS as DP_LG
    from .dreamplace_sizing import SCHEMAS as DP_SZ
    from .sizer import SCHEMAS as SIZER_PARAMS

    semantic_place = ("place.target_density", "place.cell_padding_sites")
    declared = [
        *semantic_place,
        *(
            schema.param
            for group in (DP_BASE, DP_COOPT, DP_SZ, DP_BUF, DP_LG, SIZER_PARAMS)
            for schema in group
            if schema.param.startswith(("place.", "legalization.", "timing_opt."))
        ),
    ]
    return tuple(dict.fromkeys(declared))


LEGACY_PARAM_GOVERNANCE: Final[Mapping[str, ParamGovernance]] = build_legacy_governance(
    _all_declared_legacy_params()
)


def classify_parameter(param: str) -> ParamGovernance | None:
    """Return the PlaceOpt governance record for *param*, or None if outside the 215-key set."""
    return LEGACY_PARAM_GOVERNANCE.get(param)


def validate_placeopt_explicit_parameters(explicit_params: Mapping[str, object]) -> list[str]:
    """Return clear actionable errors for explicitly set unsupported or legacy-only params."""
    errors: list[str] = []
    for param in sorted(explicit_params):
        gov = LEGACY_PARAM_GOVERNANCE.get(param)
        if gov is None:
            continue
        if gov.governance_class == "unsupported":
            errors.append(
                f"unsupported parameter {param!r} for ecc-placeopt: {gov.reason}. "
                "Remove this parameter override before running."
            )
        elif gov.governance_class == "legacy_only":
            errors.append(
                f"legacy-only parameter {param!r} cannot be set on ecc-placeopt runs: "
                f"{gov.reason}. Remove this parameter override before running."
            )
    return errors
