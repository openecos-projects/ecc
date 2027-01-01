import pytest

from chipcompiler.engine.signoff.report import extract_design_report_data
from chipcompiler.engine.signoff.report_extract import _convert_unit_to_mw, parse_power_rpt

REPORT = """Cell Internal Power  =   51.2062 uW
Net Switching Power  =   11.5906 uW
Total Dynamic Power  =   62.7968 uW
Cell Leakage Power   =    1.7151 uW
Total          5.1206e-02 mW     1.1591e-02 mW      1715.1068 nW     6.4512e-02 mW
"""


def test_parse_power_report_units_and_exponents():
    parsed = parse_power_rpt(REPORT)

    assert parsed.internal_power_mw == pytest.approx(0.0512062)
    assert parsed.switching_power_mw == pytest.approx(0.0115906)
    assert parsed.dynamic_power_mw == pytest.approx(0.0627968)
    assert parsed.leakage_power_mw == pytest.approx(0.0017151)
    assert parsed.total_power_mw == pytest.approx(0.064512)


@pytest.mark.parametrize(
    "line",
    [
        "Cell Internal Power = - mW",
        "Total Dynamic Power = . mW",
        "Net Switching Power = e mW",
        "Cell Leakage Power = +. nW",
    ],
)
def test_malformed_number_is_ignored_not_an_exception(line):
    parsed = parse_power_rpt(line)

    assert parsed.internal_power_mw is None
    assert parsed.switching_power_mw is None
    assert parsed.leakage_power_mw is None


@pytest.mark.parametrize(
    "value,unit,expected",
    [
        (2.0, "mW", 2.0),
        (2.0, "MW", 2.0e9),
        (2.0, "W", 2000.0),
        (2.0, "kW", 2.0e6),
        (2.0, "uW", 2.0e-3),
        (2.0, "nW", 2.0e-6),
        (2.0, "pW", 2.0e-9),
    ],
)
def test_unit_conversion_keeps_milli_and_mega_distinct(value, unit, expected):
    assert _convert_unit_to_mw(value, unit) == pytest.approx(expected)


def test_parse_power_report_micro_units_and_sci_voltage():
    text = "Global Operating Voltage = 1.1e+00\nTotal   51.2 µW   11.6 µW   1.7 µW   64.5 µW\n"
    parsed = parse_power_rpt(text)
    assert parsed.voltage_v == pytest.approx(1.1)
    assert parsed.total_power_mw == pytest.approx(0.0645)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"Design Layout": {"die_usage": 0.5}}, None),
        ({"Design Layout": {"core_usage": 1.2}}, 120.0),
        ({"core_utilization": 0.41321044546851}, 41.32),
        ({"core_utilization_pct": 0.5}, 0.5),
        ({"metrics": [{"id": "core_utilization", "unit": "%", "value": 0.25}]}, 0.25),
        ({"metrics": [{"id": "utilization", "unit": "ratio", "value": 1.2}]}, 120.0),
    ],
)
def test_core_usage_units_and_missing_value(payload, expected):
    data = extract_design_report_data({"step_metrics": {"harden": payload}})
    assert data.physical.core_utilization_pct == expected
    assert any(w.code == "PHYS_UTIL_OUT_OF_RANGE" for w in data.warnings) == (expected == 120)


def test_layout_areas_and_utilization_use_distinct_sources():
    data = extract_design_report_data(
        {
            "step_metrics": {
                "harden": {
                    "Design Layout": {
                        "die_area": 80,
                        "core_area": 60,
                        "die_usage": 0.2,
                        "core_physical_occupancy": 0.98,
                        "std_cell_utilization": 1.23,
                        "die_physical_occupancy": None,
                    },
                    "Instances": {"total": {"area": 60}, "logic": {"area": 15}},
                },
                "placement": {"Design Layout": {"core_usage": 0.25}},
            }
        }
    )
    assert data.physical.die_area_um2 == 80
    assert data.physical.core_area_um2 == 60
    assert data.physical.std_cell_area_um2 == 15
    assert data.physical.core_utilization_pct == 25
    assert data.physical.die_utilization_pct == 20
    assert data.physical.effective_std_cell_utilization_pct == 123
    assert data.physical.core_physical_occupancy_pct == 98
    assert data.physical.die_physical_occupancy_pct is None


def test_configured_floorplan_targets_are_not_measurements():
    data = extract_design_report_data(
        {"parameters": {"core_utilization": 0.6, "die_utilization": 0.5}}
    )
    assert data.physical.core_utilization_pct is None
    assert data.physical.die_utilization_pct is None


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"metrics": [{"id": "die_utilization", "value": 45}]}, 45),
        ({"schema_version": 3, "metrics": [{"id": "die_utilization", "value": 1.2}]}, 120),
    ],
)
def test_die_utilization_array_units(payload, expected):
    data = extract_design_report_data({"step_metrics": {"harden": payload}})
    assert data.physical.die_utilization_pct == expected


def test_collection_preserves_payload_ownership_and_unifies_setup_slack(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from chipcompiler.engine.signoff import inputs as mod
    from chipcompiler.engine.signoff.report_text import format_text_report

    ps_src = {"corner": "POST_SYNTHESIS", "reg2reg_frequency_mhz": 120.0, "frequency_mhz": 110.0}
    ws = SimpleNamespace(
        directory=tmp_path, parameters=SimpleNamespace(data={"frequency_max": 200})
    )
    monkeypatch.setattr(mod.StepDirectories, "reader_step_names", lambda self: ["sta"])
    monkeypatch.setattr(mod.StepDirectories, "path", lambda self, name: tmp_path)
    monkeypatch.setattr(mod, "_step_metric_payloads", lambda p: [ps_src, {"corner": "B"}])
    monkeypatch.setattr(mod, "_sta_corner_reports", lambda *a: ({}, None))
    collected = extract_design_report_data(mod.collect_workspace_inputs(ws))
    assert (collected.timing.fmax_mhz, collected.timing.reg2reg_fmax_mhz) == (200.0, None)

    def _setup(wns: float, **extra) -> dict:
        return {"summary": {"setup": {"wns": wns, **extra}}}

    def _slack_row(data) -> str:
        return next(line for line in format_text_report(data).splitlines() if "Setup Slack" in line)

    consistent = extract_design_report_data(
        {
            "parameters": {"Frequency max [MHz]": 200.0},
            "step_metrics": {"sta": {"corner": "POST_SYNTHESIS", "setup_wns": 0.5}},
            "sta_corner_reports": {"B": _setup(-0.25)},
        }
    )
    assert (consistent.timing.setup_wns_ns, consistent.timing.fmax_mhz) == (-0.25, 190.48)
    assert next(p for p in consistent.provenance if p.metric == "Setup WNS").corner == "B"
    assert "VIOLATION" in _slack_row(consistent)

    for sta, rep in (
        (
            {
                "corner": "A",
                "setup_wns": 1.0,
                "signoff_metrics": {"coverage": {"unparseable_corners": ["A"]}},
            },
            {},
        ),
        ({}, {"A": _setup(1.0, frequency_mhz=180.0, reg2reg_frequency_mhz=-1)}),
        (
            {},
            {
                "B": _setup(
                    0.5, corner="A", tns=-9.0, nvp=5, frequency_mhz=180.0, reg2reg_frequency_mhz=-1
                )
            },
        ),
    ):
        rej = extract_design_report_data(
            {
                "parameters": {"Frequency max [MHz]": 200.0},
                "step_metrics": {**({"sta": sta} if sta else {}), "synthesis": {"setup_wns": 0.23}},
                "sta_corner_reports": rep,
            }
        )
        assert (
            rej.timing.setup_wns_ns,
            rej.timing.setup_tns_ns,
            rej.timing.violating_endpoints_setup,
            rej.timing.fmax_mhz,
        ) == (None, None, None, None)
        assert "UNKNOWN" in _slack_row(rej)

    sta_over_rt = extract_design_report_data(
        {
            "parameters": {"Frequency max [MHz]": 200.0},
            "step_metrics": {
                "sta": _setup(
                    -0.6, corner="A", tns=-9.0, nvp=5, frequency_mhz=150.0, reg2reg_frequency_mhz=-1
                ),
                "routing": {"setup_wns": 0.5, "setup_tns": 0.0},
            },
            "sta_corner_reports": {"B": _setup(-0.25, tns=-1.0, nvp=1, frequency_mhz=190.48)},
        }
    )
    assert (
        sta_over_rt.timing.setup_wns_ns,
        sta_over_rt.timing.setup_tns_ns,
        sta_over_rt.timing.violating_endpoints_setup,
        sta_over_rt.timing.fmax_mhz,
    ) == (-0.25, -1.0, 1.0, 190.48)

    # Rejected summary.corner excluded from multi_corner_timing; inner valid owner survives;
    # and TNS uses sta_worst_*_tns_corner instead of WNS corner keys.
    rej_summary = extract_design_report_data(
        {
            "sta_corner_reports": {
                "X": {
                    "summary": {
                        "corner": "A",
                        "setup": {"wns": 0.1, "tns": -1.0, "nvp": 1, "reg2reg_frequency_mhz": -1},
                        "hold": {"wns": 0.1, "tns": 0.0, "nvp": 0},
                    }
                }
            }
        }
    )
    assert rej_summary.multi_corner_timing == []
    assert (rej_summary.timing.setup_tns_ns, rej_summary.timing.hold_wns_ns) == (None, None)

    inner_valid = extract_design_report_data(
        {
            "step_metrics": {
                "sta": {"signoff_metrics": {"coverage": {"unparseable_corners": ["A"]}}}
            },
            "sta_corner_reports": {
                "A": _setup(-0.25, corner="B", tns=-1.0, nvp=1, frequency_mhz=190.0)
            },
        }
    )
    assert (inner_valid.timing.setup_wns_ns, inner_valid.timing.setup_tns_ns) == (-0.25, -1.0)
    assert [c.corner for c in inner_valid.multi_corner_timing] == ["B"]

    tns_keys = extract_design_report_data(
        {
            "step_metrics": {
                "sta": {
                    "signoff_metrics": {"coverage": {"unparseable_corners": ["A"]}},
                    "sta_worst_setup_corner": "A",
                    "sta_worst_setup_tns_corner": "B",
                    "setup_tns": -2.5,
                    "sta_worst_hold_corner": "B",
                    "sta_worst_hold_tns_corner": "A",
                    "hold_tns": -0.5,
                }
            }
        }
    )
    assert (tns_keys.timing.setup_tns_ns, tns_keys.timing.hold_tns_ns) == (-2.5, None)
