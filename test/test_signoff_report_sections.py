import pytest

from chipcompiler.engine.signoff.report import (
    DesignReportData,
    StepMetricStore,
    extract_design_report_data,
    format_duration,
    parse_power_rpt,
    parse_qor_summary_rpt,
    parse_runtime_seconds,
)
from chipcompiler.engine.signoff.report_data import ParsedQorSummaryMetrics
from chipcompiler.engine.signoff.report_text import format_text_report
from test.flow_fixture import step_fields


class TestParsers:
    def test_parse_runtime_seconds(self):
        assert parse_runtime_seconds("0:00:18") == 18.0
        assert parse_runtime_seconds("1:02:03") == 3723.0
        assert parse_runtime_seconds("2:30") == 150.0
        assert parse_runtime_seconds(12) == 12.0
        assert parse_runtime_seconds("") is None
        assert parse_runtime_seconds(None) is None
        assert parse_runtime_seconds("x:yy") is None

    def test_format_duration(self):
        assert format_duration(18.0) == "18s"
        assert format_duration(3723.0) == "1h 2m 3s"
        assert format_duration(None) is None

    def test_parse_power_rpt(self):
        text = (
            "Global Operating Voltage = 1.08\n"
            "Cell Internal Power = 2.5 mW\n"
            "Net Switching Power = 750.0 uW\n"
            "Total Dynamic Power = 3.25 mW\n"
            "Cell Leakage Power = 12.5 uW\n"
            "Total  2.5 mW  750.0 uW  12.5 uW  3.2625 mW\n"
        )
        parsed = parse_power_rpt(text)
        assert parsed.voltage_v == 1.08
        assert parsed.internal_power_mw == 2.5
        assert parsed.switching_power_mw == 0.75
        assert parsed.dynamic_power_mw == 3.25
        assert parsed.leakage_power_mw == 0.0125
        assert parsed.total_power_mw == 3.2625

    def test_parse_power_rpt_empty(self):
        parsed = parse_power_rpt(None)
        assert parsed.total_power_mw is None

    def test_parse_qor_summary_rpt(self):
        parsed = parse_qor_summary_rpt("clk -0.12 -1.2 3 450.0MHz 0.05 0.0 0\n")
        assert parsed.wns == -0.12
        assert parsed.tns == -1.2
        assert parsed.nvp == 3.0
        assert parsed.frequency_mhz == 450.0
        assert parsed.hold_wns == 0.05

    def test_parse_qor_summary_rpt_without_single_cycle_frequency(self):
        parsed = parse_qor_summary_rpt("Summary 3.682 0.0 0 ~ 0.514 0.0 0\n")
        assert parsed == ParsedQorSummaryMetrics(
            wns=3.682,
            tns=0.0,
            nvp=0,
            frequency_mhz=None,
            hold_wns=0.514,
            hold_tns=0.0,
            hold_nvp=0,
        )

    def test_parse_qor_summary_prefers_summary_over_clk(self):
        clk = "clk 1.0 0 0 ~ +0.2 0 0\n"
        summary = "Summary 1.0 0 0 ~ -0.3 -0.3 1\n"
        assert parse_qor_summary_rpt(clk + summary) == ParsedQorSummaryMetrics(
            1.0, 0, 0, None, -0.3, -0.3, 1
        )
        assert parse_qor_summary_rpt(clk) == ParsedQorSummaryMetrics(1.0, 0, 0, None, 0.2, 0, 0)

    @pytest.mark.parametrize(
        "summary",
        [
            "Summary 1.0 0 0",
            "Summary 1.0 0 0 ~ bad 0 0",
            "Summary inf 0 0 ~ 0.2 0 0",
            "Summary nan 0 0 ~ 0.2 0 0",
            "Summary 1 0 0 ~ 0.2 0 inf",
            "Summary 1 0 0 0MHz 0.2 0 0",
            "Summary 1 0 0 -1MHz 0.2 0 0",
            "Summary 1 0 0 infMHz 0.2 0 0",
            "Summary 1 0 0 nanMHz 0.2 0 0",
        ],
    )
    def test_parse_qor_summary_does_not_use_clk_for_malformed_summary(self, summary):
        clk = "clk 1.0 0 0 ~ +0.2 0 0\n"
        assert parse_qor_summary_rpt(clk + summary) == ParsedQorSummaryMetrics()

    def test_parse_qor_summary_rpt_garbage(self):
        assert parse_qor_summary_rpt("nothing here").wns is None


class TestStepMetricStore:
    def test_query_schema3_metrics_array(self):
        store = StepMetricStore()
        store.add("routing", {"metrics": [{"id": "route_dr_total_via_count", "value": 42}]})
        value, stage, key = store.query(
            "Routing", "Via Count", ["routing"], ["route_dr_total_via_count"]
        )
        assert value == 42.0
        assert key == "route_dr_total_via_count"

    def test_query_dotted_path_and_normalized_key(self):
        store = StepMetricStore()
        store.add("post_floorplan", {"Design Layout": {"die_area": 1234.5}})
        value, _, _ = store.query(
            "Physical", "Die Area", ["post_floorplan"], ["Design Layout.die_area"]
        )
        assert value == 1234.5
        store.add("routing", {"RouteDrTotalViaCount": 7})
        assert store.query("Routing", "Via", ["routing"], ["route_dr_total_via_count"])[0] == 7.0

    def test_query_miss_returns_none(self):
        store = StepMetricStore()
        assert store.query("Physical", "Die Area", ["post_floorplan"], ["die_area"])[0] is None


class TestExtractDesignReportData:
    def _inputs(self, **overrides):
        inputs = {
            "design_name": "gcd",
            "pdk": "ics55",
            "parameters": {"Design": "gcd", "PDK": "ics55", "Frequency max [MHz]": 200.0},
            "flow": {
                "schema_version": 3,
                "steps": [
                    {
                        "name": "synthesis",
                        "tool": "yosys",
                        "state": "Success",
                        "runtime": "0:00:18",
                        "peak memory (mb)": 512,
                        **step_fields("synthesis", "yosys"),
                    },
                    {
                        "name": "routing",
                        "tool": "placeopt",
                        "state": "Success",
                        "runtime": "0:01:00",
                        **step_fields("routing", "placeopt"),
                    },
                ],
            },
            "step_metrics": {},
            "step_summaries": {},
            "sta_corner_reports": {},
            "version_info": {"ecc": "0.1.0", "ecc_tools": "0.1.0"},
        }
        inputs.update(overrides)
        return inputs

    def test_area_normalization_and_utilization(self):
        data = extract_design_report_data(
            self._inputs(
                step_metrics={
                    "harden": {
                        "metrics": [
                            {"id": "Design Layout.die_area", "value": 0.42},
                            {"id": "Design Layout.core_area", "value": 0.30},
                            {"id": "Design Layout.core_usage", "value": 0.62},
                        ]
                    },
                }
            )
        )
        assert data.physical.die_area_um2 == 420000.0
        assert data.physical.die_area_mm2 == 0.42
        assert data.physical.core_utilization_pct == 62.0
        assert data.design.design_name == "gcd"

    def test_frequency_fallback_and_fmax_derivation(self):
        data = extract_design_report_data(
            self._inputs(
                step_summaries={
                    "sta": {"setup_wns": -0.25},
                }
            )
        )
        assert data.timing.target_frequency_mhz == 200.0
        assert data.timing.target_clock_period_ns == 5.0
        assert data.timing.fmax_mhz == 190.48  # 1000 / (5.0 - (-0.25))
        assert data.timing.critical_path_delay_ns == 5.25
        # Missing setup keeps the 0.20 guard (1.0ns): 5.0 + 0.25 + 1.0 = 6.25ns.
        assert data.timing.suggested_frequency_mhz == 160.0
        assert data.timing.suggested_period_ns == 6.25

    @pytest.mark.parametrize("source", ["step_metrics", "step_summaries"])
    def test_unavailable_sta_frequency_prevents_fmax_derivation(self, source):
        feature = {"signoff_metrics": {"frequency": {"status": "unavailable"}}}
        sta = {"sta": feature} if source == "step_metrics" else feature
        inputs = self._inputs(**{source: {"sta": {"setup_wns": 3.682, **sta}}})
        data = extract_design_report_data(inputs)
        assert data.timing.fmax_mhz is None
        row = next(
            line for line in format_text_report(data).splitlines() if "Achieved Fmax" in line
        )
        assert "N/A" in row

    def test_unavailable_sta_frequency_overrides_routing_fmax(self):
        inputs = self._inputs(
            step_metrics={
                "sta": {"signoff_metrics": {"frequency": {"status": "unavailable"}}},
                "routing": {"fmax": 321.0},
            }
        )
        data = extract_design_report_data(inputs)
        assert data.timing.fmax_mhz is None
        row = next(
            line for line in format_text_report(data).splitlines() if "Achieved Fmax" in line
        )
        assert "N/A" in row

    @pytest.mark.parametrize("with_status", [True, False])
    def test_null_corner_frequencies_prevent_fmax_derivation(self, with_status):
        feature = {"signoff_metrics": {"frequency": {"status": "unavailable"}}}
        inputs = self._inputs(
            step_metrics={"sta": {"sta": feature}} if with_status else {},
            sta_corner_reports={
                "MAX_125/RCworst": {"summary": {"setup": {"wns": 3.682, "frequency_mhz": None}}},
                "MIN_m40/Cbest": {"summary": {"setup": {"wns": 3.9, "frequency_mhz": None}}},
            },
        )
        data = extract_design_report_data(inputs)
        assert data.timing.setup_wns_ns == 3.682
        assert data.timing.fmax_mhz is None

    def test_suggested_frequency_is_absent_inside_the_guard_band(self):
        data = extract_design_report_data(
            self._inputs(
                step_summaries={
                    "sta": {"setup_wns": 0.5},
                }
            )
        )
        # +0.5ns of slack on a 5.0ns target is inside the 1.0ns guard band.
        assert data.timing.fmax_mhz is not None
        assert data.timing.suggested_frequency_mhz is None
        assert data.timing.suggested_period_ns is None

    def test_corner_rollup_min_wns(self):
        data = extract_design_report_data(
            self._inputs(
                sta_corner_reports={
                    "MAX_125/RCworst": {"setup_wns": 0.1, "hold_wns": 0.02},
                    "MIN_m40/Cbest": {"setup_wns": -0.3, "hold_wns": 0.05},
                }
            )
        )
        assert [c.corner for c in data.multi_corner_timing] == ["MAX_125/RCworst", "MIN_m40/Cbest"]
        assert data.multi_corner_timing[0].status == "pass"
        assert data.multi_corner_timing[1].status == "fail"
        assert data.multi_corner_timing[0].temperature_c == 125.0
        assert data.multi_corner_timing[1].temperature_c == -40.0
        assert data.timing.setup_wns_ns == -0.3  # min rollup
        # No corner reported an endpoint count, so none is invented.
        assert data.timing.violating_endpoints_setup is None

    def test_corner_without_slack_is_unknown(self):
        data = extract_design_report_data(
            self._inputs(
                sta_corner_reports={
                    "MAX_125/RCworst": {"frequency_mhz": 200.0},
                }
            )
        )
        (corner,) = data.multi_corner_timing
        assert corner.status == "unknown"
        assert corner.setup_wns_ns is None
        assert corner.violating_endpoints_setup is None

    def test_drc_status_from_metrics(self):
        data = extract_design_report_data(
            self._inputs(
                step_metrics={
                    "drc": {"metrics": [{"id": "drc_count", "value": 0}]},
                }
            )
        )
        assert data.verification.drc_status == "clean"
        data = extract_design_report_data(
            self._inputs(
                step_metrics={
                    "drc": {"drc_count": 5},
                }
            )
        )
        assert data.verification.drc_status == "violations"
        assert data.verification.drc_count == 5.0

    def test_execution_stages_built_from_flow(self):
        data = extract_design_report_data(self._inputs())
        assert [s.stage for s in data.execution.stages] == ["synthesis", "routing"]
        assert data.execution.stages[0].runtime_seconds == 18.0
        assert data.execution.stages[0].runtime_formatted == "18s"
        assert data.execution.stages[0].peak_memory_mb == 512.0
        assert data.execution.total_runtime_seconds == 78.0
        assert data.execution.peak_memory_mb == 512.0

    def test_utilization_out_of_range_warns(self):
        data = extract_design_report_data(
            self._inputs(
                step_metrics={
                    "harden": {"metrics": [{"id": "Design Layout.core_usage", "value": 150.0}]},
                }
            )
        )
        assert data.physical.core_utilization_pct == 150.0
        assert data.warnings[0].code == "PHYS_UTIL_OUT_OF_RANGE"


class TestFormatTextReport:
    def _full_data(self):
        data = extract_design_report_data(
            {
                "design_name": "gcd",
                "pdk": "ics55",
                "parameters": {"Frequency max [MHz]": 200.0},
                "flow": {
                    "schema_version": 3,
                    "steps": [
                        {
                            "name": "synthesis",
                            "tool": "yosys",
                            "state": "Success",
                            "runtime": "0:00:18",
                            **step_fields("synthesis", "yosys"),
                        }
                    ],
                },
                "step_metrics": {
                    "harden": {
                        "metrics": [
                            {"id": "Design Layout.die_area", "value": 0.42},
                            {"id": "Design Layout.core_usage", "value": 0.62},
                        ]
                    },
                    "drc": {"drc_count": 0},
                },
                "sta_corner_reports": {"MAX_125/RCworst": {"setup_wns": 0.01, "hold_wns": 0.02}},
                "version_info": {"gui": "1.2.3"},
            }
        )
        return data

    def test_full_report_layout(self):
        report = format_text_report(self._full_data())
        lines = report.splitlines()
        assert lines[0].startswith("===")
        assert "ECOS STUDIO - DESIGN SUMMARY REPORT" in lines[0]
        assert report.endswith("END OF REPORT")
        for header in (
            "1. PHYSICAL & AREA METRICS",
            "2. TIMING CLOSURE & PERFORMANCE",
            "3. CLOCK TREE & QUALITY",
            "4. MULTI-CORNER TIMING",
            "5. ROUTING & CONGESTION",
            "6. POWER ANALYSIS",
            "7. PHYSICAL VERIFICATION",
            "8. FLOW EXECUTION COST",
        ):
            assert f"[ {header} ]" in lines
        assert "MAX_125/RCworst" in report
        assert "CLEAN (0 violations)" in report
        # WIDTH=78 is nominal; the GUI's multi-corner header itself is 82 cols.
        assert all(len(line) <= 84 for line in lines)

    def test_empty_report_collapses_conditional_rows(self):
        report = format_text_report(DesignReportData())
        assert "Macro Count / Area" not in report
        assert "IO Pins" not in report
        assert "UNRUN" in report
        assert "Die Area" in report  # unconditional rows stay with placeholders


def test_verification_reads_antenna_check_step_before_legacy_fallbacks():
    data = extract_design_report_data(
        {
            "step_metrics": {
                "antenna_check": {
                    "metrics": [{"id": "antenna_violation_count", "value": 3, "unit": "count"}]
                },
                "drc": {"antenna_violations": 99},
            }
        }
    )
    assert data.verification.antenna_violations == 3.0
    fallback = extract_design_report_data({"step_metrics": {"drc": {"antenna_violations": 7}}})
    assert fallback.verification.antenna_violations == 7.0
