import json

import pytest

from chipcompiler.tools.ecc.power_artifacts import (
    power_report_path,
    power_step_path,
    publish_power_summary,
)
from chipcompiler.tools.ecc.sta_qor import read_power_step_summary_json

_SUMMARY = """Cell Internal Power  =    1.0161 mW
Net Switching Power  =  600.8317 uW
Total Dynamic Power  =    1.6170 mW
Cell Leakage Power   =  175.5564 uW
"""


def test_published_power_groups_use_column_units_and_explicit_total(tmp_path):
    report = tmp_path / "power_analysis.rpt"
    report.write_text(
        "Global Operating Voltage = 1.2\nDynamic Power Units = 1mW\nLeakage Power Units = 1nW\n"
        + _SUMMARY
        + """Power Group    Power    Power    Power    Power   (   %    )  Attrs
clock_network    0.6319    0.1592    16164.8604   0.8073  (  45.04%)  i
register     4.9390e-02    1.4322e-02  27781.5325  9.1494e-02  (   5.10%)
combinational    0.3348    0.4273   131610.0162   0.8937  (  49.86%)
Total          1.0161 mW   0.6008 mW   175556.4091 nW   1.7925 mW
"""
    )
    feature = tmp_path / "feature"
    standalone = publish_power_summary(tmp_path, feature, report_path=report)
    step = power_step_path(feature)
    payload = json.loads(step.read_text())
    assert (
        json.loads(standalone.read_text())
        == payload["power_summary"]
        == {
            "schema_version": 1,
            "internal_uw": 1016.1,
            "switching_uw": 600.8317,
            "dynamic_uw": 1617.0,
            "leakage_uw": 175.5564,
        }
    )
    assert read_power_step_summary_json(step) is not None
    assert (payload["operating_voltage_v"], payload["total_uw"]) == (1.2, 1792.5)
    clock, register, combinational = payload["power_groups"]
    assert (clock["attrs"], clock["percent"], register["total_uw"]) == ("i", 45.04, 91.494)
    assert combinational == {
        "group": "combinational",
        "internal_uw": 334.8,
        "switching_uw": 427.3,
        "leakage_uw": pytest.approx(131.6100162),
        "total_uw": 893.7,
        "percent": 49.86,
        "attrs": "",
    }


@pytest.mark.parametrize(("unit", "factor"), [("W", 1e6), ("mW", 1e3), ("uW", 1), ("nW", 1e-3)])
def test_power_units_and_missing_total_fallback(tmp_path, unit, factor):
    report = power_report_path(tmp_path)
    report.parent.mkdir()
    report.write_text(
        f"Dynamic Power Units = 1{unit}\nLeakage Power Units = 1{unit}\n"
        + _SUMMARY
        + "memory 1 2 3 6 (100.00%)\n"
    )
    feature = tmp_path / "feature"
    publish_power_summary(tmp_path, feature)
    payload = json.loads(power_step_path(feature).read_text())
    assert payload["total_uw"] == pytest.approx(1792.5564)
    assert payload["power_groups"] == [
        {
            "group": "memory",
            "internal_uw": factor,
            "switching_uw": 2 * factor,
            "leakage_uw": 3 * factor,
            "total_uw": 6 * factor,
            "percent": 100.0,
            "attrs": "",
        }
    ]
