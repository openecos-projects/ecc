import json

import pytest

from chipcompiler.tools.ecc.estimation.constraints import constraints
from chipcompiler.tools.ecc.estimation.reports import read_results
from chipcompiler.tools.ecc.sta_qor import POST_SYNTHESIS_STA_CORNER


def test_inferred_clock_and_frequency_only_budget():
    plan = constraints(None, None, 50, no_clock=False)
    resolved = plan.resolve({"inferredClocks": ["fast", "slow"], "confirmedClockless": False})
    assert resolved.source == "generated_from_args"
    assert resolved.port == "fast"
    assert b"set_input_delay 4.0" in resolved.content
    assert b"set_output_delay 4.0" in resolved.content
    assert b'remove_from_collection [all_inputs] [get_ports "fast"]' in resolved.content


def test_empty_sdc_and_confirmed_clockless(tmp_path):
    source = tmp_path / "design.sdc"
    source.write_text("  \n")
    plan = constraints(source, None, None, no_clock=False)
    result = plan.resolve({"inferredClocks": [], "confirmedClockless": True})
    assert result.source == "auto_inferred"
    assert b"set_max_delay 10.0 -from [all_inputs] -to [all_outputs]" in result.content


def test_project_timing_inputs(tmp_path):
    source = tmp_path / "constraints.toml"
    source.write_text("""primary_clocks = "create_clock -name core -period 8 [get_ports clock]"
generated_clocks = ""
clock_groups = ""
io_constraints = "set_output_delay 1 -clock core [all_outputs]"
timing_exceptions = ""
""")
    result = constraints(source, "other", 200, no_clock=False)
    assert (result.source, result.port, result.frequency) == ("user_sdc", "clock", 125)
    assert b"set_output_delay 1" in result.content


@pytest.mark.parametrize(("period", "expected"), [(10, 125.0), (2, None), (0, None)])
def test_report_fallback_and_fmax(tmp_path, period, expected):
    directory = tmp_path / POST_SYNTHESIS_STA_CORNER
    directory.mkdir()
    (directory / "qor_summary.json").write_text(
        json.dumps(
            {
                "path_groups": [{"name": "clk"}],
                "summary": {"setup": {"wns": 2, "tns": 0, "nvp": 0, "frequency_mhz": 999}},
            }
        )
    )
    (directory / "timing_max_in2out.rpt").write_text("""
  Startpoint: a (input port clocked by clk)
  Endpoint: y (output port clocked by clk)
  a (in)              1 0.0 4.0 r
  u1/Y (INV)         33 0.5 4.5 f
  u2/Y (BUF)          1 1.5 6.0 f
  y (out)               0.0 6.0 f
  data arrival time         6.0
  data required time        8.0
  slack (MET)               2.0
""")
    status, sta, paths = read_results(
        tmp_path, tmp_path, {"clockPeriodNs": period, "targetFrequencyMhz": 100}, 1, set()
    )
    assert status == "complete" and sta is not None
    assert sta["postSynthFmaxMhz"] == expected
    assert paths == [
        {
            "rank": 1,
            "pathGroup": "in2out",
            "startpoint": "a",
            "endpoint": "y",
            "arrivalNs": 6,
            "requiredNs": 8,
            "slackNs": 2,
            "logicLevels": 2,
            "cellDelayNs": 2,
            "netDelayNs": 0,
            "bottleneckHint": "high_fanout",
            "topCells": [
                {"instance": "u2", "master": "BUF", "delayNs": 1.5},
                {"instance": "u1", "master": "INV", "delayNs": 0.5},
            ],
        }
    ]


def test_missing_reports_differ_from_unconstrained_design(tmp_path):
    directory = tmp_path / POST_SYNTHESIS_STA_CORNER
    directory.mkdir()
    assert read_results(tmp_path, tmp_path, {}, 1, set()) == ("sta_failed", None, [])
    (directory / "qor_summary.json").write_text(
        '{"path_groups":[],"summary":{"setup":null,"hold":null}}'
    )
    assert read_results(tmp_path, tmp_path, {}, 1, set()) == ("no_constrained_paths", None, [])
