"""Failing setup groups must not inherit iSTA's rounded-up target MHz."""

import json
from unittest.mock import Mock

import pytest

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.sdc import (
    NO_CLOCK_VIRTUAL_CLOCK,
    custom_step_sdc_path,
    signoff_sdc_path,
)
from chipcompiler.tools.ecc.execution import parallel, scenarios
from chipcompiler.tools.ecc.execution.frequency import (
    normalize_sta_qor_summary,
    resolve_corner_clock_periods,
)
from chipcompiler.tools.ecc.execution.timing import run_prepared_sta
from chipcompiler.utility import json_read
from test.tools.ecc.power_fakes import FakePowerModule
from test.tools.ecc.sta_requests import signoff_step

CORNER = "MAX_125/Cworst"


def _generated(ws, **parameters):
    ws.parameters.data.update(parameters)
    return signoff_sdc_path(
        ws,
        ws.directory / "corner.tcl",
        post_cts=True,
        corner="MAX",
        rc_para="Cworst",
        has_io_cells=False,
    )


def _group(name, wns=-0.039, mhz: float = 80):
    return {"name": name, "setup": {"wns": wns, "frequency_mhz": mhz, "tns": -1, "nvp": 1}}


def _write_summary(directory, *groups):
    first = next(group["setup"] for group in groups if group["setup"] is not None)
    summary = {"setup": first, "hold": {"wns": 0.2}}
    path = directory / "qor_summary.json"
    path.write_text(json.dumps({"path_groups": groups, "summary": summary}))
    return path


def _paths(directory, *paths):
    records = [
        {
            "analysis_type": analysis,
            "path_id": str(index),
            "path_group": group,
            "slack_ns": slack,
            "start_point": "a",
            "end_point": "b",
            "launch_clock": launch,
            "capture_clock": group,
            "check_type": analysis,
            "stages": [],
        }
        for index, (group, launch, slack, analysis) in enumerate(paths)
    ]
    (directory / "timing_paths.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "corner": CORNER,
                "path_limit": len(records),
                "paths": records,
            }
        )
    )


@pytest.mark.parametrize(("mhz", "wns", "expected"), [(80, -0.039, 79.75), (10, -0.001, 9.99)])
def test_failing_setup_is_floored_once_for_group_and_summary(tmp_path, mhz, wns, expected):
    ws = Workspace(directory=tmp_path)
    sdc = _generated(ws, clock="clk", frequency_max=mhz)
    periods = resolve_corner_clock_periods(ws, sdc, "MAX", has_io_cells=False)
    path = _write_summary(tmp_path, _group("CLK_clk", wns, mhz))
    normalize_sta_qor_summary(path, CORNER, periods)
    group = _group("CLK_clk", wns, expected)
    assert json_read(path) == {
        "path_groups": [group],
        "summary": {"setup": group["setup"], "hold": {"wns": 0.2}},
    }
    stat = path.stat()
    normalize_sta_qor_summary(path, CORNER, periods)
    assert path.stat().st_ino == stat.st_ino
    assert path.stat().st_mtime_ns == stat.st_mtime_ns


@pytest.mark.parametrize(
    ("wns", "mhz"),
    [(0, 80), (1, 80), (None, 80), (float("nan"), 80), (-1, None), (-1, 0), (-1, float("inf"))],
)
def test_nonfailing_or_unmeasured_checks_are_not_rewritten(tmp_path, wns, mhz):
    path = _write_summary(tmp_path, _group("clk", wns, mhz))
    original = path.read_bytes()
    normalize_sta_qor_summary(path, CORNER, {"clk": 12.5})
    assert path.read_bytes() == original


def test_worst_setup_launch_clock_overrides_group_and_uses_precise_slack(tmp_path):
    ws = Workspace(directory=tmp_path)
    sdc = _generated(
        ws,
        sdc={
            "primary_clocks": "create_clock -name A -period 10 [get_ports a]\n"
            "create_clock -name B -period 10.01 [get_pins b/CK]",
            "generated_clock_txt": "create_generated_clock -name D -source [get_ports a] "
            "-divide_by 2 [get_pins flop/Q]",
        },
    )
    periods = resolve_corner_clock_periods(ws, sdc, "MAX", has_io_cells=False)
    assert periods == {"A": 10, "VA": 10, "B": 10.01, "D": 20}
    assert resolve_corner_clock_periods(ws, sdc, "MAX", has_io_cells=True) == {
        "A": 10,
        "B": 10.01,
        "D": 20,
    }
    groups = [_group(name, -0.001, 100) for name in ("B", "default", "A", "VA")]
    path = _write_summary(tmp_path, *groups)
    _paths(
        tmp_path,
        ("B", "B", -0.0009, "setup"),
        ("B", "A", -0.0014, "setup"),
        ("B", "B", -1.5, "hold"),
        ("default", "D", -0.001, "setup"),
        ("A", "unknown", -0.001, "setup"),
        ("VA", "B", -0.5, "setup"),
    )
    normalize_sta_qor_summary(path, CORNER, periods)
    data = json_read(path)
    assert data["path_groups"] == [
        _group("B", -0.001, 99.98),
        _group("default", -0.001, 49.99),
        _group("A", -0.001, 100),
        _group("VA", -0.001, 99.89),
    ]
    assert data["summary"]["setup"] == data["path_groups"][0]["setup"]


def test_unexported_cross_clock_group_keeps_native_launch_frequency(tmp_path):
    path = _write_summary(tmp_path, _group("CAPTURE", -0.100, 50))
    _paths(tmp_path, ("LAUNCH", "LAUNCH", -0.2, "setup"))
    original = path.read_bytes()
    normalize_sta_qor_summary(path, CORNER, {"LAUNCH": 20, "CAPTURE": 10})
    assert path.read_bytes() == original


def test_corner_specific_legacy_and_clockless_budgets(tmp_path):
    ws = Workspace(directory=tmp_path)
    ws.pdk.sdc = _generated(ws, sdc={"clock_list": "clk MAX:80 MIN:100"})
    path = tmp_path / "scenario.tcl"
    assert resolve_corner_clock_periods(ws, path, "MAX", has_io_cells=False) == {
        "CLK_clk": 12.5,
        "VCLK_clk": 12.5,
    }
    assert resolve_corner_clock_periods(ws, path, "MIN", has_io_cells=True) == {"CLK_clk": 10}
    ws.parameters.data = {"frequency_max": 50}
    assert resolve_corner_clock_periods(ws, path, "MAX", has_io_cells=False) == {
        NO_CLOCK_VIRTUAL_CLOCK: 20,
    }


@pytest.mark.parametrize(
    "declarations",
    [
        "create_clock -name SYS -period 12.5 [get_ports clk]",
        'create_clock -name CORE -period 10 [get_ports clk]\ncatch "source $::env(PROJECT_SDC)"',
        "set_units -time ps\ncreate_clock -name CORE -period 10000 [get_ports clk]",
        """if {[info exists ::env(PROJECT_SDC)]} {
    source $::env(PROJECT_SDC)
    return
}
create_clock -name CORE -period 10 [get_ports clk]""",
    ],
)
def test_external_custom_tcl_sdc_preserves_native_frequency(tmp_path, declarations):
    ws = Workspace(directory=tmp_path)
    source = tmp_path / "user clocks.sdc"
    source.write_text(declarations + "\n")
    ws.pdk.sdc = source
    wrapper = custom_step_sdc_path(source, tmp_path, post_cts=True)
    periods = resolve_corner_clock_periods(ws, wrapper, "MAX", has_io_cells=False)
    assert periods == {}
    path = _write_summary(tmp_path, _group("CORE", wns=-0.100, mhz=50))
    original = path.read_bytes()
    normalize_sta_qor_summary(path, CORNER, periods)
    assert path.read_bytes() == original


def test_managed_sdc_scales_periods_by_liberty_time_unit(tmp_path):
    ws = Workspace(directory=tmp_path)
    sdc = _generated(ws, sdc={"primary_clocks": "create_clock -name CORE -period 10 [get_ports c]"})
    ps_lib = tmp_path / "std_ps.lib"
    ps_lib.write_text('library(demo) {\n  time_unit : "1ps";\n}\n')
    unquoted_ps_lib = tmp_path / "unquoted_ps.lib"
    unquoted_ps_lib.write_text(
        "library(demo) {\n  /* " + ("x" * 70000) + " */\n  time_unit : 1ps;\n}\n"
    )
    ns_lib = tmp_path / "std_ns.lib"
    ns_lib.write_text('library(demo) {\n  time_unit : "1ns";\n}\n')
    omitted_lib = tmp_path / "omitted.lib"
    omitted_lib.write_text("library(demo) {\n  cell(INV) {}\n}\n")

    for lib in (ps_lib, unquoted_ps_lib):
        periods = resolve_corner_clock_periods(
            ws, sdc, "MAX", has_io_cells=True, liberty_files=[lib]
        )
        assert periods == {"CORE": pytest.approx(0.010)}
        path = _write_summary(tmp_path, _group("CORE", wns=-0.990, mhz=1000))
        normalize_sta_qor_summary(path, CORNER, periods)
        assert json_read(path)["summary"]["setup"]["frequency_mhz"] == 1000.0

    # Mixed or omitted Liberty time units preserve native MHz.
    for libs in ([ps_lib, ns_lib], [omitted_lib]):
        assert (
            resolve_corner_clock_periods(ws, sdc, "MAX", has_io_cells=True, liberty_files=libs)
            == {}
        )


@pytest.mark.parametrize("name", ["default", "**async_default**", "**clock_gating_default**"])
def test_nonclock_buckets_never_borrow_a_later_setup_frequency(tmp_path, name):
    path = _write_summary(tmp_path, _group(name), _group("clk"))
    (tmp_path / "timing_paths.json").write_text("invalid")
    normalize_sta_qor_summary(path, CORNER, {name: 12.5, "clk": 12.5})
    data = json_read(path)
    assert data["path_groups"] == [_group(name), _group("clk", mhz=79.75)]
    assert data["summary"]["setup"] == _group(name)["setup"]


def test_summary_requires_matching_wns_on_first_non_null_setup(tmp_path):
    path = _write_summary(tmp_path, {"name": "hold", "setup": None}, _group("clk"))
    data = json_read(path)
    data["summary"]["setup"]["wns"] = -0.2
    path.write_text(json.dumps(data))
    normalize_sta_qor_summary(path, CORNER, {"clk": 12.5})
    data["path_groups"][1]["setup"]["frequency_mhz"] = 79.75
    assert json_read(path) == data


@pytest.mark.parametrize("workers", [1, 2])
def test_all_corners_normalized_after_barrier_before_save_and_analysis(
    timing_workspace, monkeypatch, workers
):
    ws = timing_workspace
    ws.parameters.data["frequency_max"] = 80
    step = signoff_step(ws, StepEnum.STA)
    step.input.def_ = ws.directory / "gcd.def"
    assert step.input.def_ is not None
    step.input.def_.touch()
    items = scenarios.collect_sta_signoff_items(ws, step)[:2]
    lib = ws.directory / "in.lib"
    lib.write_text('library(demo) {\n  time_unit : "1ns";\n}\n')
    for item in items:
        item["liberty_files"] = [str(lib)]
    module = Mock()
    module.feature_sammry = FakePowerModule().feature_sammry
    summaries = []

    def execute(*, feature_dir, **kwargs):
        for path in summaries:
            assert json_read(path)["summary"]["setup"] == _group("CLK_clk")["setup"]
        feature_dir.mkdir(parents=True, exist_ok=True)
        summaries.append(_write_summary(feature_dir, _group("CLK_clk")))

    def run_pool(spec, handler, jobs, workers, check):
        for job in jobs:
            handler(module, job)

    module.run_timing.side_effect = execute
    monkeypatch.setattr(parallel, "run_corner_pool", run_pool)

    def check(**kwargs):
        assert len(summaries) == len(items) == 2
        assert step.feature.dir is not None
        for corner in parallel.sta_signoff_item_corners(items):
            data = json_read(step.feature.dir / corner / "qor_summary.json")
            assert data["summary"]["setup"] == _group("CLK_clk", mhz=79.75)["setup"]
        return True

    ops = Mock()
    ops.save_data.side_effect = ops.run_analysis.side_effect = check
    assert run_prepared_sta(
        ws,
        step,
        module,
        workers=workers,
        ops=ops,
        collect_sta_signoff_items=lambda *_: items,
        _workspace_sta_config_path=scenarios._workspace_sta_config_path,
    )
    ops.save_data.assert_called_once()
    ops.run_analysis.assert_called_once()


def test_min_liberty_unit_mismatch_preserves_native_frequency_in_run_prepared_sta(timing_workspace):
    ws = timing_workspace
    ws.parameters.data["frequency_max"] = 80
    step = signoff_step(ws, StepEnum.STA)
    items = scenarios.collect_sta_signoff_items(ws, step)[:1]
    max_lib = ws.directory / "a_max.lib"
    max_lib.write_text('library(a_max) {\n  time_unit : "1ns";\n}\n')
    min_lib = ws.directory / "z_min.lib"
    min_lib.write_text("library(z_min) {\n  time_unit : 1ps;\n}\n")
    items[0].update(liberty_files=[str(max_lib)], min_liberty_files=[str(min_lib)])
    module = Mock()
    module.feature_sammry = FakePowerModule().feature_sammry

    def execute(*, feature_dir, **kwargs):
        feature_dir.mkdir(parents=True, exist_ok=True)
        _write_summary(feature_dir, _group("CLK_clk"))

    module.run_timing.side_effect = execute
    ops = Mock()
    ops.save_data.return_value = True
    assert run_prepared_sta(
        ws,
        step,
        module,
        ops=ops,
        collect_sta_signoff_items=lambda *_: items,
        _workspace_sta_config_path=scenarios._workspace_sta_config_path,
    )
    summary = module.run_timing.call_args.kwargs["feature_dir"] / "qor_summary.json"
    assert json_read(summary)["summary"]["setup"]["frequency_mhz"] == 80
