import json

import pytest

from chipcompiler.data.step.notices import log_notices


@pytest.mark.parametrize(
    ("step", "line", "code"),
    [
        ("cts", "Clock sinks=0, path depth min/max=0/0", "cts.zero_clock_sinks"),
        (
            "synthesis",
            "Warning: treating undefined module PLL as a blackbox",
            "synthesis.blackbox_inferred",
        ),
        ("sta", "Warning: 13 unconstrained endpoints", "sta.unconstrained_endpoints"),
        ("antenna_check", "Loaded 0 rules. 0 violations", "check.zero_rules_loaded"),
        (
            "placement",
            "Warning: target_density 0.4 is smaller than utilization 0.522, ignored",
            "place.target_density_ignored",
        ),
    ],
)
def test_success_notices(tmp_path, step, line, code):
    log = tmp_path / "tool.log"
    log.write_text(line)
    notices = log_notices(log, step_name=step, step_dir=tmp_path)
    assert [(n["code"], n.get("level")) for n in notices] == [(code, "warning")]


def test_current_report_overrides_log_and_clockless_mode(tmp_path):
    log = tmp_path / "cts.log"
    log.write_text("clock sinks=0")
    path = tmp_path / "feature.json"
    path.write_text(json.dumps({"cts": {"clock_sinks": 24}}))
    assert log_notices(log, step_name="cts", step_dir=tmp_path) == []
    path.write_text(json.dumps({"cts": {"clock_sinks": 0}}))
    assert log_notices(log, step_name="cts", step_dir=tmp_path, no_clock=True) == []


def test_zero_rules_requires_both_counts(tmp_path):
    (tmp_path / "feature.json").write_text(json.dumps({"rules_loaded": 0, "drc_count": 0}))
    assert (
        log_notices(None, step_name="drc", step_dir=tmp_path)[0]["code"]
        == "check.zero_rules_loaded"
    )
    (tmp_path / "feature.json").write_text(json.dumps({"drc_count": 0}))
    assert log_notices(None, step_name="drc", step_dir=tmp_path) == []


def test_clocked_synthesis_zero_registers(tmp_path):
    log = tmp_path / "yosys.log"
    log.write_text("Clock port: clk\nFF count: 0\n")
    assert log_notices(log, step_name="synthesis")[0]["code"] == "synthesis.blackbox_inferred"


def test_cts_native_clock_sink_summary(tmp_path):
    feature = tmp_path / "feature/cts.step.json"
    feature.parent.mkdir()
    feature.write_text(
        json.dumps(
            {
                "cts": {
                    "timing_quality": {
                        "availability": "available",
                        "clock_count": 2,
                        "clocks": [
                            {"clock": "clk", "sink_count": 0},
                            {"clock": "aux", "sink_count": 0},
                        ],
                    }
                }
            }
        )
    )
    assert (
        log_notices(None, step_name="cts", step_dir=tmp_path)[0]["code"] == "cts.zero_clock_sinks"
    )
