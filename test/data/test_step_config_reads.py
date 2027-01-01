"""Parameter invalidation follows the config fields each tool declares it reads."""

from types import SimpleNamespace

from chipcompiler.data.step_config_reads import ConfigRead
from chipcompiler.data.workspace.parameters import workspace_param_step
from chipcompiler.params import lookup_schema
from chipcompiler.rtl2gds.builder import build_flow_range, build_rtl2gds_flow


def test_a_read_overlaps_writes_inside_or_around_its_field():
    read = ConfigRead("routing", ("RT", "-top_routing_layer"))

    assert [
        read.overlaps(key, path)
        for key, path in (
            ("routing", ("RT", "-top_routing_layer")),
            ("routing", ("RT",)),
            ("routing", ("RT", "-thread_number")),
            ("sta", ("RT", "-top_routing_layer")),
        )
    ] == [True, True, False, False]


def test_io_cell_file_invalidates_macro_placement_when_pre_floorplan_is_outside_the_flow():
    flow = build_flow_range("macro_placement", "post_floorplan")
    steps = [{"name": str(step), "tool": str(tool)} for step, tool, _ in flow]
    workspace = SimpleNamespace(flow=SimpleNamespace(steps=lambda: steps))
    schema = lookup_schema("floorplan.io_placer.io_cell.file_path")

    assert workspace_param_step(schema, workspace) == "macro_placement"


def test_a_parameter_invalidates_from_the_first_step_reading_its_field():
    steps = [{"name": str(step), "tool": str(tool)} for step, tool, _ in build_rtl2gds_flow()]
    workspace = SimpleNamespace(flow=SimpleNamespace(steps=lambda: steps))
    params = (
        "route.RT.-thread_number",
        "route.top_layer",
        "sta.liberty",
        "sta.max_parallel_corners",
        "sta.output_sdf",
        "timing_opt.vt_suffixes",
        "timing_opt.setup_global_routing_rc",
        "timing_opt.hold_margin",
        "timing_opt.hold_rc_mode",
        "timing_opt.global_routing_rc",
        "timing_opt.placement_wire_rc_corner",
        "timing_opt.placement_wire_resistance_ohm_per_um",
        "timing_opt.placement_wire_capacitance_pf_per_um",
        "placeopt.phase2_engine",
        "placeopt.phase2_max_cones",
        "placeopt.enable_two_tier_hfn",
        "placeopt.cone_opt_windows",
        "placeopt.cone_opt_area_budget",
        "placeopt.dr_mode",
        "placeopt.enable_wcl_setup_guard",
    )

    assert {param: workspace_param_step(lookup_schema(param), workspace) for param in params} == {
        # Only the router reads its thread count.
        "route.RT.-thread_number": "routing",
        # iFP uses routing bounds for macro protection.
        "route.top_layer": "macro_placement",
        # PlaceOpt reads the whole STA and optimization configs from placement.
        "sta.liberty": "placement",
        "sta.max_parallel_corners": "placement",
        "sta.output_sdf": "placement",
        "timing_opt.vt_suffixes": "placement",
        "timing_opt.setup_global_routing_rc": "placement",
        "timing_opt.hold_margin": "placement",
        "timing_opt.hold_rc_mode": "placement",
        "timing_opt.global_routing_rc": "placement",
        "timing_opt.placement_wire_rc_corner": "placement",
        "timing_opt.placement_wire_resistance_ohm_per_um": "placement",
        "timing_opt.placement_wire_capacitance_pf_per_um": "placement",
        "placeopt.phase2_engine": "placement",
        "placeopt.phase2_max_cones": "placement",
        "placeopt.enable_two_tier_hfn": "placement",
        "placeopt.cone_opt_windows": "placement",
        "placeopt.cone_opt_area_budget": "placement",
        # DR mode and the cold-corner guard affect routing only.
        "placeopt.dr_mode": "routing",
        "placeopt.enable_wcl_setup_guard": "routing",
    }
