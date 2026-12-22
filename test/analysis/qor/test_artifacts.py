from pathlib import Path

import pytest

from chipcompiler.analysis.qor.artifacts import (
    ClockSkewFacts,
    CoreEgrFacts,
    LayoutRouteFacts,
    read_clock_skew_facts,
    read_core_egr_facts,
    read_emir_facts,
    read_layout_and_route_facts,
)
from chipcompiler.data.step import StepDirectories
from test.analysis.qor.helpers import make_metric, write_json


@pytest.fixture
def directories(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    return StepDirectories.from_records(root, [])


def _grid(directories) -> Path:
    feature = directories.path("placement") / "feature"
    write_json(
        feature / "placement.db.json",
        {
            "Design Layout": {
                "die_bounding_width": 4,
                "die_bounding_height": 4,
                "core_bounding_width": 2,
                "core_bounding_height": 2,
            }
        },
    )
    path = feature / "egr_congestion_map/place_egr_union_overflow.csv"
    path.parent.mkdir()
    path.write_text("0,0,0,0\n1,0,2,0\n3,4,0,0\n5,6,0,0\n")
    return path


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ("", (2, 6, 4)),
        ("margin = 1", (2, 6, 4)),
        ("bounding_box = [0,0,2,2]", (4, 18, 6)),
        ("margin = [0,0,2,2]", (4, 18, 6)),
        ("bounding_box = [1,2]", (2, 6, 4)),
    ],
)
def test_core_grid_coordinates_and_origin(directories, params, expected):
    path = _grid(directories)
    root = directories.root
    (root / "home").mkdir()
    (root / "home/params.toml").write_text("[params.core]\n" + params)
    facts = read_core_egr_facts(root, directories, {"placement": "Success"}, None)
    e0, e1, e2 = expected
    assert facts == CoreEgrFacts(16, 4, e0, e1, e2, path.relative_to(root).as_posix())
    assert (
        read_core_egr_facts(root, directories, {"placement": "Success"}, path.relative_to(root))
        == facts
    )


def test_invalid_or_stale_grid_is_unknown(directories):
    path = _grid(directories)
    root = directories.root
    assert read_core_egr_facts(root, directories, {"placement": "Invalid"}, None) is None
    for contents in ("1,2\n1\n", "nan\n", "-1\n", "oops", ""):
        path.write_text(contents)
        assert read_core_egr_facts(root, directories, {"placement": "Success"}, None) is None
    outside = root.parent / "outside.csv"
    outside.write_text("1\n")
    path.unlink()
    path.symlink_to(outside)
    assert read_core_egr_facts(root, directories, {"placement": "Success"}, None) is None


def test_prefiller_growth_and_route_facts_use_current_steps(directories):
    states: dict[str, str] = dict.fromkeys(
        ("post_floorplan", "placement", "routing", "filler", "rcx", "sta"), "Success"
    )
    for step, area in (
        ("post_floorplan", 40),
        ("placement", 44),
        ("routing", 48),
        ("filler", 90),
        ("rcx", 90),
        ("sta", 90),
    ):
        write_json(
            directories.path(step) / "feature" / f"{step}.db.json",
            {
                "Instances": {"logic": {"area": area}, "macros": {"area": 10}},
                "Design Layout": {"core_area": 100, "die_area": 250},
                "Nets": {
                    "wire_len_signal": 140,
                    "wire_len_clock": 5,
                    "num_pins": 100,
                    "num_total": 23,
                },
            },
        )
    facts = read_layout_and_route_facts(directories.root, directories, states)
    route = directories.name("routing") + "/feature/routing.db.json"
    initial = directories.name("post_floorplan") + "/feature/post_floorplan.db.json"
    assert facts == LayoutRouteFacts(
        48, 10, 0, 100, 250, route, 40, initial, 140, 5, 100, 23, route
    )
    states["routing"] = "Invalid"
    facts = read_layout_and_route_facts(directories.root, directories, states)
    assert facts and facts.prefiller_std_cell_area == 44 and facts.route_signal_wirelength is None


def test_clock_skew_requires_measured_intra_clock_paths(directories):
    root = directories.root
    feature = directories.path("sta") / "feature"
    states = {"sta": "Success"}
    path = {
        "launch_clock": "clk",
        "capture_clock": "clk",
        "launch_clock_network_delay_ns": 0.12,
        "capture_clock_network_delay_ns": 0.25,
    }
    write_json(
        feature / "typ/timing_paths.json",
        {
            "hold": [
                dict(path, launch_clock_virtual=True),
                dict(path, capture_clock="other"),
                dict(path, launch_clock_network_delay_ns=0),
            ]
        },
    )
    assert read_clock_skew_facts(root, directories, states, {}) is None
    for corner, delay in (("fast", 0.20), ("slow", 0.62)):
        write_json(
            feature / corner / "rc/timing_paths.json",
            {"setup": [dict(path, capture_clock_network_delay_ns=delay)]},
        )
    assert read_clock_skew_facts(root, directories, states, {}) == ClockSkewFacts(
        0.50, "sta_paths", directories.name("sta") + "/feature/slow/rc/timing_paths.json"
    )
    key = "cts_worst_optimized_skew_ns"
    assert read_clock_skew_facts(
        root, directories, states, {key: make_metric(key, 0)}
    ) == ClockSkewFacts(0, "cts")
    assert read_clock_skew_facts(root, directories, {}, {}) is None


@pytest.mark.parametrize("structured", [False, True])
def test_emir_normalizes_both_rails_and_ignores_incomplete_steps(directories, structured):
    root = directories.root
    report = directories.path("emir") / "report"
    report.mkdir(parents=True)
    if structured:
        items = [
            {"details": {"voltage_v": v, "ideal_voltage_v": ideal}}
            for v, ideal in [(0.08, 0), (0.97, 1)]
        ]
        write_json(
            report / "ir_drop.json", {"schema": "ecos.emir.ir.v1", "views": [{"items": items}]}
        )
    else:
        (report / "ir.rpt").write_text(".80 1 VDD (0,0) M1\n")
        (report / "design.ir.worst").write_text(
            "Voltage Ideal Net XY Layer\n.08 0 VSS (0,0) M1\n.97 1 VDD (0,0) M1\n"
        )
    (report / "em_summary.csv").write_text(
        "applicable,evaluated,violations,coverage_percent\n20,10,2,50\n"
    )
    facts = read_emir_facts(root, directories, {"emir": "Success"})
    assert facts is not None
    assert (
        facts.max_ir_drop_pct,
        facts.vdd_worst_drop_pct,
        facts.vss_worst_bounce_pct,
    ) == pytest.approx((0.08, 0.03, 0.08))
    assert (
        facts.em_applicable,
        facts.em_evaluated,
        facts.em_violations,
        facts.em_coverage_percent,
    ) == (20, 10, 2, 50)
    assert read_emir_facts(root, directories, {"emir": "Incomplete"}) is None


@pytest.mark.parametrize("structured", [False, True])
def test_emir_ir_drop_greater_than_ground_bounce(directories, structured):
    """IR drop (8%) exceeds ground bounce (3%) — max should be the IR drop."""
    root = directories.root
    report = directories.path("emir") / "report"
    report.mkdir(parents=True)
    if structured:
        items = [
            {"details": {"voltage_v": v, "ideal_voltage_v": ideal}}
            for v, ideal in [(0.92, 1), (0.03, 0)]  # VDD drop=8%, VSS bounce=3%
        ]
        write_json(
            report / "ir_drop.json", {"schema": "ecos.emir.ir.v1", "views": [{"items": items}]}
        )
    else:
        (report / "ir.rpt").write_text(".92 1 VDD (0,0) M1\n")
        (report / "design.ir.worst").write_text(
            "Voltage Ideal Net XY Layer\n.03 0 VSS (0,0) M1\n.92 1 VDD (0,0) M1\n"
        )
    facts = read_emir_facts(root, directories, {"emir": "Success"})
    assert facts is not None
    assert (
        facts.max_ir_drop_pct,   # max(0.08, 0.03) = 0.08 (IR drop wins)
        facts.vdd_worst_drop_pct,# 0.08
        facts.vss_worst_bounce_pct, # 0.03
    ) == pytest.approx((0.08, 0.08, 0.03))


@pytest.mark.parametrize("structured", [False, True])
def test_emir_only_ir_drop_no_ground_bounce(directories, structured):
    """Only VDD IR drop present — ground bounce is None."""
    root = directories.root
    report = directories.path("emir") / "report"
    report.mkdir(parents=True)
    if structured:
        items = [
            {"details": {"voltage_v": v, "ideal_voltage_v": ideal}}
            for v, ideal in [(0.95, 1)]  # VDD drop=5%, no VSS sample
        ]
        write_json(
            report / "ir_drop.json", {"schema": "ecos.emir.ir.v1", "views": [{"items": items}]}
        )
    else:
        (report / "ir.rpt").write_text(".95 1 VDD (0,0) M1\n")
    facts = read_emir_facts(root, directories, {"emir": "Success"})
    assert facts is not None
    assert (
        facts.max_ir_drop_pct,   # 0.05 (only IR drop)
        facts.vdd_worst_drop_pct,# 0.05
        facts.vss_worst_bounce_pct, # None (no VSS sample)
    ) == pytest.approx((0.05, 0.05, None))


def test_emir_only_ground_bounce_requires_nominal(directories):
    """Only VSS ground bounce sample with no VDD nominal — bounce is None."""
    root = directories.root
    report = directories.path("emir") / "report"
    report.mkdir(parents=True)
    # No VDD sample (ideal > 0), only a VSS bounce sample (ideal == 0).
    # Without a nominal VDD, bounce cannot be normalized.
    (report / "design.ir.worst").write_text(
        "Voltage Ideal Net XY Layer\n.08 0 VSS (0,0) M1\n"
    )
    facts = read_emir_facts(root, directories, {"emir": "Success"})
    assert facts is not None
    assert (
        facts.max_ir_drop_pct,   # None (no VDD drop, no nominal for bounce)
        facts.vdd_worst_drop_pct,# None
        facts.vss_worst_bounce_pct, # None (no nominal to normalize)
    ) == (None, None, None)


def test_emir_no_rail_samples(directories):
    """No IR samples at all — both drop and bounce are None."""
    root = directories.root
    report = directories.path("emir") / "report"
    report.mkdir(parents=True)
    (report / "ir.rpt").write_text("Voltage Ideal Net XY Layer\n")  # header only
    facts = read_emir_facts(root, directories, {"emir": "Success"})
    assert facts is not None
    assert (
        facts.max_ir_drop_pct,
        facts.vdd_worst_drop_pct,
        facts.vss_worst_bounce_pct,
    ) == (None, None, None)
