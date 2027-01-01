#!/usr/bin/env python

import json

import pytest

from chipcompiler.tools.ecc.sta_qor import (
    StaPowerSummary,
    StaQorSummary,
    read_power_step_summary_json,
    read_sta_power_summary,
    read_sta_power_summary_json,
    read_sta_qor_summary,
    sta_power_summary_payload,
)

REAL_POWER_REPORT = """Design : gcd
Operating Conditions: ICS_N55_H7BR_ss_mos_RCworst_1.08_125
Analysis Effort : low
Wire Load Model : ZeroWireload
Global Operating Voltage = 1.08

Dynamic Power Units = 1mW
Leakage Power Units = 1nW

Cell Internal Power  =   51.2062 uW
Net Switching Power  =   11.5906 uW
Total Dynamic Power  =   62.7968 uW
Cell Leakage Power   =    1.7151 uW

                 Internal         Switching           Leakage            Total
Power Group      Power            Power               Power              Power   (   %    )  Attrs
--------------------------------------------------------------------------------------------------
register       3.6408e-02        2.5064e-03          364.6992        3.9279e-02  (  60.89%)
combinational  1.4798e-02        9.0842e-03         1350.4076        2.5233e-02  (  39.11%)
--------------------------------------------------------------------------------------------------
Total          5.1206e-02 mW     1.1591e-02 mW      1715.1068 nW     6.4512e-02 mW
"""


def test_read_sta_power_summary_parses_real_report(tmp_path):
    report_path = tmp_path / "power.rpt"
    report_path.write_text(REAL_POWER_REPORT, encoding="utf-8")

    assert read_sta_power_summary(report_path) == StaPowerSummary(
        path=report_path,
        internal_uw=51.2062,
        switching_uw=11.5906,
        dynamic_uw=62.7968,
        leakage_uw=1.7151,
    )


def test_read_sta_power_summary_normalizes_units(tmp_path):
    report_path = tmp_path / "power.rpt"
    report_path.write_text(
        "Cell Internal Power  =  1.5 mW\n"
        "Net Switching Power  =  200 nW\n"
        "Total Dynamic Power  =  2.5e-03 W\n"
        "Cell Leakage Power   =  3000 pW\n",
        encoding="utf-8",
    )

    assert read_sta_power_summary(report_path) == StaPowerSummary(
        path=report_path,
        internal_uw=1500.0,
        switching_uw=0.2,
        dynamic_uw=2500.0,
        leakage_uw=0.003,
    )


def test_read_sta_power_summary_returns_none_for_missing_file(tmp_path):
    assert read_sta_power_summary(tmp_path / "power.rpt") is None


def test_read_sta_power_summary_returns_none_for_empty_file(tmp_path):
    report_path = tmp_path / "power.rpt"
    report_path.write_text("", encoding="utf-8")

    assert read_sta_power_summary(report_path) is None


def test_read_sta_power_summary_returns_none_when_summary_line_missing(tmp_path):
    report_path = tmp_path / "power.rpt"
    report_path.write_text(
        "Cell Internal Power  =  51.2062 uW\n"
        "Net Switching Power  =  11.5906 uW\n"
        "Total Dynamic Power  =  62.7968 uW\n",
        encoding="utf-8",
    )

    assert read_sta_power_summary(report_path) is None


def test_read_sta_power_summary_returns_none_for_invalid_number(tmp_path):
    report_path = tmp_path / "power.rpt"
    report_path.write_text(
        "Cell Internal Power  =  unknown uW\n"
        "Net Switching Power  =  11.5906 uW\n"
        "Total Dynamic Power  =  62.7968 uW\n"
        "Cell Leakage Power   =  1.7151 uW\n",
        encoding="utf-8",
    )

    assert read_sta_power_summary(report_path) is None


def test_read_sta_power_summary_returns_none_for_duplicate_summary_line(tmp_path):
    report_path = tmp_path / "power.rpt"
    report_path.write_text(
        "Cell Internal Power  =  51.2062 uW\n"
        "Cell Internal Power  =  51.2062 uW\n"
        "Net Switching Power  =  11.5906 uW\n"
        "Total Dynamic Power  =  62.7968 uW\n"
        "Cell Leakage Power   =  1.7151 uW\n",
        encoding="utf-8",
    )

    assert read_sta_power_summary(report_path) is None


def test_read_sta_power_summary_returns_none_for_non_utf8_content(tmp_path):
    report_path = tmp_path / "power.rpt"
    report_path.write_bytes(b"Cell Internal Power  =  51.2062 uW\n\xff\xfe\r\x00")

    assert read_sta_power_summary(report_path) is None


def test_sta_power_summary_json_round_trip(tmp_path):
    summary_path = tmp_path / "power_summary.json"
    summary = StaPowerSummary(
        path=tmp_path / "power.rpt",
        internal_uw=51.2062,
        switching_uw=11.5906,
        dynamic_uw=62.7968,
        leakage_uw=1.7151,
    )
    summary_path.write_text(json.dumps(sta_power_summary_payload(summary)), encoding="utf-8")

    assert read_sta_power_summary_json(summary_path) == StaPowerSummary(
        path=summary_path,
        internal_uw=51.2062,
        switching_uw=11.5906,
        dynamic_uw=62.7968,
        leakage_uw=1.7151,
    )


def test_power_step_summary_json_reads_nested_power_summary(tmp_path):
    step_path = tmp_path / "power_analysis.step.json"
    step_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step": "power_analysis",
                "power_summary": {
                    "schema_version": 1,
                    "internal_uw": 51.2062,
                    "switching_uw": 11.5906,
                    "dynamic_uw": 62.7968,
                    "leakage_uw": 1.7151,
                },
                "run": {"state": "Success"},
            }
        ),
        encoding="utf-8",
    )

    assert read_power_step_summary_json(step_path) == StaPowerSummary(
        path=step_path,
        internal_uw=51.2062,
        switching_uw=11.5906,
        dynamic_uw=62.7968,
        leakage_uw=1.7151,
    )


def test_read_sta_power_summary_json_returns_none_for_wrong_schema_version(tmp_path):
    summary_path = tmp_path / "power_summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "internal_uw": 51.2062,
                "switching_uw": 11.5906,
                "dynamic_uw": 62.7968,
                "leakage_uw": 1.7151,
            }
        ),
        encoding="utf-8",
    )

    assert read_sta_power_summary_json(summary_path) is None


def test_power_step_summary_json_rejects_wrong_step(tmp_path):
    step_path = tmp_path / "power_analysis.step.json"
    step_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step": "sta",
                "power_summary": {
                    "schema_version": 1,
                    "internal_uw": 1.0,
                    "switching_uw": 2.0,
                    "dynamic_uw": 3.0,
                    "leakage_uw": 4.0,
                },
            }
        ),
        encoding="utf-8",
    )

    assert read_power_step_summary_json(step_path) is None


def test_read_sta_power_summary_json_returns_none_when_field_missing(tmp_path):
    summary_path = tmp_path / "power_summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "internal_uw": 51.2062,
                "switching_uw": 11.5906,
                "dynamic_uw": 62.7968,
            }
        ),
        encoding="utf-8",
    )

    assert read_sta_power_summary_json(summary_path) is None


def test_read_sta_power_summary_json_returns_none_for_malformed_json(tmp_path):
    summary_path = tmp_path / "power_summary.json"
    summary_path.write_text("{not json\n", encoding="utf-8")

    assert read_sta_power_summary_json(summary_path) is None


def _write_qor_summary(path, design_statistics, *, frequency_mhz=100):
    payload = {
        "path_groups": [],
        "summary": {
            "setup": {"wns": 1.0, "tns": 0.0, "nvp": 0, "frequency_mhz": frequency_mhz},
            "hold": {"wns": 0.1, "tns": 0.0, "nvp": 0},
        },
    }
    if design_statistics is not None:
        payload["design_statistics"] = design_statistics
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("omit_frequency", [False, True], ids=["null", "omitted"])
def test_read_sta_qor_summary_without_single_cycle_frequency(tmp_path, omit_frequency):
    # USB MAX_125/Cworst has a virtual IO clock on the worst setup path.
    path = tmp_path / "qor_summary.json"
    setup = {"wns": 3.226, "tns": 0.0, "nvp": 0, "frequency_mhz": None}
    summary_setup = dict(setup)
    if omit_frequency:
        del summary_setup["frequency_mhz"]
    hold = {"wns": 0.094, "tns": 0.0, "nvp": 0}
    payload = {
        "path_groups": [
            {"name": "VCLK_clk_48", "setup": setup, "hold": {**hold, "wns": 5.199}},
            {"name": "CLK_clk_48", "setup": {**setup, "wns": 3.702}, "hold": hold},
            {
                "name": "**async_default**",
                "setup": {**setup, "wns": 4.903},
                "hold": {**hold, "wns": 0.800},
            },
        ],
        "summary": {"setup": summary_setup, "hold": hold},
        "design_statistics": {
            "cap": 0,
            "fanout": 0,
            "tran": 0,
            "tdrc": 0,
            "min_period": 0,
            "min_pulse_width": 0,
            "cella": 8408,
            "bufs": None,
            "leafs_k": 2,
            "tnets_k": None,
            "ctbuf": None,
            "regs": None,
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert read_sta_qor_summary("MAX_125/Cworst", path, require_hold=True) == StaQorSummary(
        corner="MAX_125/Cworst",
        path=path,
        setup_wns=3.226,
        setup_tns=0.0,
        setup_nvp=0,
        frequency_mhz=None,
        hold_wns=0.094,
        hold_tns=0.0,
        hold_nvp=0,
        max_transition_violations=0,
        max_capacitance_violations=0,
        max_fanout_violations=0,
    )


@pytest.mark.parametrize("require_hold", [True, False])
@pytest.mark.parametrize("frequency", [0, -1, "100", "bad", True, float("inf"), float("nan")])
def test_read_sta_qor_summary_rejects_invalid_frequency(tmp_path, require_hold, frequency):
    path = tmp_path / "qor_summary.json"
    _write_qor_summary(path, None, frequency_mhz=frequency)
    assert read_sta_qor_summary("MAX_125/Cworst", path, require_hold=require_hold) is None


def test_read_sta_qor_summary_reads_drv_counts(tmp_path):
    path = tmp_path / "qor_summary.json"
    _write_qor_summary(path, {"tran": 7, "cap": 9, "fanout": 0})

    summary = read_sta_qor_summary("MAX_125/Cworst", path)

    assert summary is not None
    assert summary.max_transition_violations == 7
    assert summary.max_capacitance_violations == 9
    assert summary.max_fanout_violations == 0


def test_read_sta_qor_summary_leaves_missing_drv_counts_unset(tmp_path):
    path = tmp_path / "qor_summary.json"
    _write_qor_summary(path, {"tran": 0, "cap": None, "fanout": -1})

    summary = read_sta_qor_summary("MAX_125/Cworst", path)
    assert summary is not None
    assert summary.max_transition_violations == 0
    assert summary.max_capacitance_violations is None
    assert summary.max_fanout_violations is None

    _write_qor_summary(path, None)
    summary = read_sta_qor_summary("MAX_125/Cworst", path)
    assert summary is not None
    assert summary.max_transition_violations is None


def test_safe_dir_name_never_returns_a_path_traversal_component():
    from chipcompiler.tools.ecc.sta_qor import _safe_dir_name

    assert _safe_dir_name("..") == "__"
    assert _safe_dir_name(" . ") == "_"
    assert _safe_dir_name("../x") == ".._x"
    assert _safe_dir_name("ss_0p72v.m40c") == "ss_0p72v.m40c"
    assert _safe_dir_name("") == "unknown"


def _nvp_qor_summary(setup_nvp: object, hold_nvp: object = 0):
    return {
        "path_groups": [],
        "summary": {
            "setup": {"wns": 0.1, "tns": 0.0, "nvp": setup_nvp, "frequency_mhz": 100.0},
            "hold": {"wns": 0.1, "tns": 0.0, "nvp": hold_nvp},
        },
    }


def test_integral_float_nvp_keeps_the_corner(tmp_path):
    from chipcompiler.tools.ecc.sta_qor import read_sta_qor_summary

    path = tmp_path / "sta.json"
    path.write_text(json.dumps(_nvp_qor_summary(3.0, 0.0)), encoding="utf-8")

    summary = read_sta_qor_summary("c", path)

    assert summary is not None
    assert (summary.setup_nvp, summary.hold_nvp) == (3, 0)
    assert type(summary.setup_nvp) is int


def test_invalid_nvp_still_drops_the_corner(tmp_path):
    from chipcompiler.tools.ecc.sta_qor import read_sta_qor_summary

    path = tmp_path / "sta.json"
    for bad in (-1, -1.0, 1.5, float("inf"), "3", True, None):
        path.write_text(json.dumps(_nvp_qor_summary(bad), allow_nan=True), encoding="utf-8")
        assert read_sta_qor_summary("c", path) is None, bad


def test_build_metrics_sta_omits_drv_counts_when_corners_are_incomplete(tmp_path):
    from chipcompiler.data import OriginDesign, StepEnum, Workspace
    from chipcompiler.tools.ecc import builder
    from chipcompiler.tools.ecc.metrics import build_metrics_sta

    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    cfg = tmp_path / "sta_ecc.json"
    cfg.write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "temperature": 125},
                    {"corner": "MIN", "temperature": -40},
                ],
                "signoff": [{"MAX": ["RCworst"], "MIN": ["Cbest"]}],
            }
        ),
        encoding="utf-8",
    )
    workspace.config[StepEnum.STA.value] = cfg
    step = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.STA.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    builder.build_step_space(step)
    assert step.feature.dir is not None
    payload = _nvp_qor_summary(0, 0)
    payload["design_statistics"] = {"tran": 0, "cap": 0, "fanout": 0}
    c1_dir = step.feature.dir / "MAX_125" / "RCworst"
    c1_dir.mkdir(parents=True)
    (c1_dir / "qor_summary.json").write_text(json.dumps(payload), encoding="utf-8")
    (c1_dir / "timing_paths.json").write_text(
        json.dumps(
            {"schema_version": 1, "corner": "MAX_125/RCworst", "path_limit": 0, "paths": []}
        ),
        encoding="utf-8",
    )

    metrics = build_metrics_sta(workspace, step)
    assert metrics is not None
    assert metrics.data["sta_corner_count"] == 1
    assert metrics.data["sta_expected_corner_count"] == 2
    assert "sta_max_transition_violation_count" not in metrics.data


def test_build_metrics_sta_suggests_frequency_only_outside_the_guard_band(tmp_path):
    from chipcompiler.data import OriginDesign, StepEnum, Workspace
    from chipcompiler.tools.ecc import builder
    from chipcompiler.tools.ecc.metrics import build_metrics_sta

    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    cfg = tmp_path / "sta_ecc.json"
    cfg.write_text(
        json.dumps(
            {
                "liberty": [{"corner": "MAX", "temperature": 125}],
                "signoff": [{"MAX": ["RCworst"]}],
            }
        ),
        encoding="utf-8",
    )
    workspace.config[StepEnum.STA.value] = cfg
    step = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.STA.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    builder.build_step_space(step)
    assert step.feature.step is not None
    # SDC target 200MHz -> 5ns period; the 0.20 guard band is 1ns wide.
    step.feature.step.write_text(
        json.dumps(
            {"constraints": {"sdc": {"availability": "available", "target_frequency_mhz": 200}}}
        ),
        encoding="utf-8",
    )
    assert step.feature.dir is not None
    corner_dir = step.feature.dir / "MAX_125" / "RCworst"
    corner_dir.mkdir(parents=True)
    summary_path = corner_dir / "qor_summary.json"
    (corner_dir / "timing_paths.json").write_text(
        json.dumps(
            {"schema_version": 1, "corner": "MAX_125/RCworst", "path_limit": 0, "paths": []}
        ),
        encoding="utf-8",
    )

    def write_summary(wns):
        payload = _nvp_qor_summary(0, 0)
        payload["design_statistics"] = {"tran": 0, "cap": 0, "fanout": 0}
        payload["summary"]["setup"]["wns"] = wns
        summary_path.write_text(json.dumps(payload), encoding="utf-8")

    # +0.5ns slack sits inside [0, 1ns]: the target is fine, nothing to suggest.
    write_summary(0.5)
    metrics = build_metrics_sta(workspace, step)
    assert metrics is not None
    assert "Suggested Frequency [MHz]" not in metrics.data

    # -0.5ns misses the target: 5 + 0.5 + 1 = 6.5ns -> 153.85 MHz.
    write_summary(-0.5)
    metrics = build_metrics_sta(workspace, step)
    assert metrics is not None
    assert metrics.data["Suggested Frequency [MHz]"] == pytest.approx(1000 / 6.5)
