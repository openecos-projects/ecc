"""Parameter invalidation follows the config fields each tool declares it reads."""

from types import SimpleNamespace

import pytest

from chipcompiler.data.tool.config_reads import ConfigRead, step_config_keys, step_config_reads
from chipcompiler.data.types import ToolName
from chipcompiler.data.workspace.parameters import first_parameter_reader, workspace_param_step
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
        "sta.signoff",
        "sta.input_pins",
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
        "route.top_layer": "pre_floorplan",
        # PlaceOpt needs timing scenarios, not STA worker or report settings.
        "sta.liberty": "placement",
        "sta.signoff": "placement",
        "sta.input_pins": "sta",
        "sta.max_parallel_corners": "sta",
        "sta.output_sdf": "sta",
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


@pytest.mark.parametrize(
    ("tool", "step"),
    [
        (ToolName.PLACEOPT, "placement"),
        (ToolName.PLACEOPT, "cts"),
        (ToolName.PLACEOPT, "routing"),
        ("dreamplace", "placement"),
        ("dreamplace", "diff_opt"),
        ("dreamplace", "diff_sizing"),
    ],
)
def test_timing_reads_in_partial_flows(tool, step):
    flow = [(step, tool), ("sta", ToolName.ECC)]
    steps = [{"name": name, "tool": tool} for name, tool in flow]
    workspace = SimpleNamespace(flow=SimpleNamespace(steps=lambda: steps))
    for key in (
        "sta.liberty",
        "sta.signoff",
        "sta.max_parallel_corners",
        "sta.input_pins",
        "sta.output_sdf",
    ):
        schema = lookup_schema(key)
        assert schema is not None
        timing = key in ("sta.liberty", "sta.signoff")
        assert first_parameter_reader(schema, flow[:1]) == (step if timing else None)
        assert workspace_param_step(schema, workspace) == (step if timing else "sta")

    if tool == "dreamplace":
        assert step_config_keys(step, tool) == ("dreamplace", "sta")
        assert any(
            read.overlaps("sta", ("STA", "-min_slew_degradation"))
            for read in step_config_reads(step, tool)
        )
