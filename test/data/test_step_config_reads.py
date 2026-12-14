"""Parameter invalidation follows the config fields each tool declares it reads."""

from types import SimpleNamespace

from chipcompiler.data.step_config_reads import ConfigRead
from chipcompiler.data.workspace.parameters import workspace_param_step
from chipcompiler.params import lookup_schema
from chipcompiler.rtl2gds.builder import build_rtl2gds_flow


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


def test_a_parameter_invalidates_from_the_first_step_reading_its_field():
    steps = [{"name": str(step), "tool": str(tool)} for step, tool, _ in build_rtl2gds_flow()]
    workspace = SimpleNamespace(flow=SimpleNamespace(steps=lambda: steps))
    params = (
        "route.RT.-thread_number",
        "route.top_layer",
        "sta.liberty",
        "sta.max_parallel_corners",
        "timing_opt.vt_suffixes",
        "timing_opt.hold_margin",
        "timing_opt.hold_rc_mode",
        "timing_opt.global_routing_rc",
        "timing_opt.placement_wire_rc_corner",
        "timing_opt.placement_wire_resistance_ohm_per_um",
        "timing_opt.placement_wire_capacitance_pf_per_um",
    )

    assert {param: workspace_param_step(lookup_schema(param), workspace) for param in params} == {
        # Only the router reads its thread count.
        "route.RT.-thread_number": "routing",
        # DreamPlace's GPU global router reads the layer bounds first.
        "route.top_layer": "macro_placement",
        # Timing-driven placement reads the STA config before Sizer's hold pass.
        "sta.liberty": "placement",
        # Timing-driven placement hands the whole STA config to its timer.
        "sta.max_parallel_corners": "placement",
        # Preplace and timing optimization both read Sizer's VT suffixes.
        "timing_opt.vt_suffixes": "preplace",
        # Hold repair settings are read by timing optimization only.
        "timing_opt.hold_margin": "timing_optimization",
        "timing_opt.hold_rc_mode": "timing_optimization",
        "timing_opt.global_routing_rc": "timing_optimization",
        "timing_opt.placement_wire_rc_corner": "timing_optimization",
        "timing_opt.placement_wire_resistance_ohm_per_um": "timing_optimization",
        "timing_opt.placement_wire_capacitance_pf_per_um": "timing_optimization",
    }
