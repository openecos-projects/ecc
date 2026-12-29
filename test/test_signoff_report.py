import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.engine.signoff import SignoffPackageCollector, generate_text_report
from chipcompiler.engine.signoff.report import (
    DesignReportData,
    StepMetricStore,
    collect_workspace_report,
    extract_design_report_data,
    format_duration,
    parse_power_rpt,
    parse_qor_summary_rpt,
    parse_runtime_seconds,
)
from chipcompiler.engine.signoff.report_text import format_text_report
from test.flow_fixture import current_flow_document, step_fields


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
                        "tool": "ecc",
                        "state": "Success",
                        "runtime": "0:01:00",
                        **step_fields("routing", "ecc"),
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


def _write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(payload, f)


def _make_workspace(tmp_path, *, full=True):
    root = tmp_path / "ws"
    _write_json(
        root / "home" / "flow.json",
        {
            "schema_version": 3,
            "steps": [
                {
                    "name": "synthesis",
                    "tool": "yosys",
                    "state": "Success",
                    "runtime": "0:00:18",
                    "peak memory (mb)": 256,
                    **step_fields("synthesis", "yosys"),
                },
                {
                    "name": "harden",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("harden", "ecc"),
                },
                {
                    "name": "drc",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("drc", "ecc"),
                },
            ],
        },
    )
    if full:
        from chipcompiler.data.workspace.config import save_workspace_config

        assert save_workspace_config(root, {"design": "gcd", "pdk": "ics55"})
        _write_json(
            root / "harden_ecc" / "analysis" / "qor_metrics.json",
            {
                "metrics": [
                    {"id": "Design Layout.die_area", "value": 0.42},
                ]
            },
        )
        _write_json(root / "drc_ecc" / "analysis" / "qor_metrics.json", {"drc_count": 2})
    return SimpleNamespace(
        directory=str(root),
        name="gcd",
        flow=SimpleNamespace(data={}),
        config={},
    )


@pytest.mark.parametrize(
    "sta,power,synthesis,corners,setup,hold,mw",
    [
        ("Ongoing", "Unstart", "Ongoing", [], None, None, None),
        ("Unstart", "Ongoing", "Unstart", [], None, None, None),
        ("Incomplete", "Invalid", "Skipped", [], None, None, None),
        ("Ongoing", "Unstart", "Success", ["POST_SYNTHESIS"], -0.5, 0.05, 2.0),
        ("Unstart", "Success", "Success", ["POST_SYNTHESIS"], -0.5, 0.05, 3.0),
        ("Success", "Ongoing", "Success", ["MAX_125/Cworst"], -1.0, -2, None),
        (None, None, None, ["MAX_125/Cworst"], -1.0, None, 3.0),
    ],
)
def test_report_uses_only_current_timing_and_power_sources(
    tmp_path, sta, power, synthesis, corners, setup, hold, mw
):
    if sta is not None:
        steps = [
            {"name": "synthesis", "tool": "yosys", "state": synthesis},
            {"name": "sta", "tool": "ecc", "state": sta},
            {"name": "power_analysis", "tool": "ecc", "state": power},
        ]
        _write_json(tmp_path / "home/flow.json", current_flow_document(steps))
    config = tmp_path / "sta.json"
    _write_json(
        config,
        {"liberty": [{"corner": "MAX", "temperature": 125}], "signoff": [{"MAX": ["Cworst"]}]},
    )
    _write_json(tmp_path / "sta_ecc/feature/MAX_125/Cworst/qor_summary.json", {"setup_wns": -1})
    _write_json(tmp_path / "sta_ecc/analysis/qor_metrics.json", {"hold_wns": -2})
    _write_json(
        tmp_path / "power_analysis_ecc/feature/power_analysis.step.json", {"total_power_mw": 99}
    )
    report = tmp_path / "power_analysis_ecc/report"
    report.mkdir()
    (report / "power_analysis.rpt").write_text("Total Dynamic Power = 3 mW")
    synth = tmp_path / "synthesis_yosys/report"
    synth.mkdir(parents=True)
    (synth / "qor_summary.rpt").write_text("clk -0.5 -1 3 450MHz 0.05 0 0")
    (synth / "power.rpt").write_text("Total Dynamic Power = 2 mW")

    data = collect_workspace_report(SimpleNamespace(directory=tmp_path, config={"sta": config}))

    assert [row.corner for row in data.multi_corner_timing] == corners
    assert (data.timing.setup_wns_ns, data.timing.hold_wns_ns, data.power.total_power_mw) == (
        setup,
        hold,
        mw,
    )


class TestCollectWorkspaceReport:
    def test_collect_populated_workspace(self, tmp_path):
        data = collect_workspace_report(_make_workspace(tmp_path, full=True))
        assert data.design.design_name == "gcd"
        assert data.design.pdk == "ics55"
        assert data.physical.die_area_um2 == 420000.0
        assert data.verification.drc_count == 2.0
        assert data.execution.stages[0].peak_memory_mb == 256.0

    def test_collect_minimal_workspace_does_not_raise(self, tmp_path):
        data = collect_workspace_report(_make_workspace(tmp_path, full=False))
        assert data.design.design_name == "gcd"
        assert data.physical.die_area_um2 is None
        assert data.verification.drc_status == "unrun"

    def test_collect_uses_loaded_workspace_parameters(self, tmp_path):
        workspace = _make_workspace(tmp_path, full=False)
        workspace.name = ""
        workspace.parameters = SimpleNamespace(data={"design": "from_params", "pdk": "from_pdk"})

        data = collect_workspace_report(workspace)

        assert data.design.design_name == "from_params"
        assert data.design.pdk == "from_pdk"

    def test_collect_reads_power_analysis_report(self, tmp_path):
        workspace = _make_workspace(tmp_path, full=True)
        _write_json(
            Path(workspace.directory) / "home" / "flow.json",
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": "synthesis",
                        "tool": "yosys",
                        "state": "Success",
                        **step_fields("synthesis", "yosys"),
                    },
                    {
                        "name": "power_analysis",
                        "tool": "ecc",
                        "state": "Success",
                        **step_fields("power_analysis", "ecc"),
                    },
                ],
            },
        )
        report_path = (
            Path(workspace.directory)
            / "power_analysis_ecc"
            / "data"
            / "pw"
            / "power_reporter"
            / "power.rpt"
        )
        report_path.parent.mkdir(parents=True)
        report_path.write_text(
            "Total Dynamic Power = 2.5 mW\nCell Leakage Power = 500 uW\n",
            encoding="utf-8",
        )

        data = collect_workspace_report(workspace)

        assert data.power.total_power_mw == 3.0

    def test_generate_text_report_end_to_end(self, tmp_path):
        report = generate_text_report(_make_workspace(tmp_path, full=True))
        assert report.splitlines()[0].startswith("===")
        assert "gcd" in report

    def test_generate_text_report_refresh_option(self, tmp_path, monkeypatch):
        calls = []

        class FakeFlow:
            def __init__(self, workspace):
                self.workspace = workspace

            def collect_signoff_package(self, options):
                calls.append(options)

        monkeypatch.setattr("chipcompiler.engine.flow.runner.EngineFlow", FakeFlow)
        generate_text_report(_make_workspace(tmp_path), refresh_analysis=True)
        assert calls and calls[0].archive is False
        assert calls[0].materialize is False
        assert calls[0].refresh_analysis is True

    def test_collector_text_report_delegates(self, tmp_path, monkeypatch):
        seen = {}

        def fake_generate(workspace):
            seen["workspace"] = workspace
            return "REPORT"

        monkeypatch.setattr(
            "chipcompiler.engine.signoff.collector.generate_text_report", fake_generate
        )
        workspace: Any = _make_workspace(tmp_path)
        assert workspace is not None
        assert SignoffPackageCollector(workspace).text_report() == "REPORT"
        assert seen["workspace"] is workspace


def _make_flow_workspace(root, directories: dict[tuple[str, str], str]):
    steps = [
        {
            "name": name,
            "tool": tool,
            "state": "Success",
            "category": "CHECKER" if name == "drc" else "PNR",
            "directory": directory,
        }
        for (name, tool), directory in directories.items()
    ]
    _write_json(root / "home" / "flow.json", {"schema_version": 3, "steps": steps})
    from chipcompiler.data.workspace.config import save_workspace_config

    assert save_workspace_config(root, {"design": "gcd", "pdk": "ics55"})
    harden = directories[("harden", "ecc")]
    drc = directories[("drc", "ecc")]
    _write_json(
        root / harden / "analysis" / "qor_metrics.json",
        {"metrics": [{"id": "Design Layout.die_area", "value": 0.42}]},
    )
    _write_json(root / drc / "analysis" / "qor_metrics.json", {"drc_count": 2})
    return SimpleNamespace(
        directory=str(root), name="gcd", flow=SimpleNamespace(data={}), config={}
    )


def test_indexed_step_directories_report_like_the_legacy_layout(tmp_path):
    names = {("synthesis", "yosys"): "synthesis_yosys", ("drc", "ecc"): "drc_ecc"}
    names[("harden", "ecc")] = "harden_ecc"
    indexed = {key: f"{index:02d}_{name}" for index, (key, name) in enumerate(names.items(), 1)}

    legacy_data = collect_workspace_report(_make_flow_workspace(tmp_path / "legacy", names))
    indexed_data = collect_workspace_report(_make_flow_workspace(tmp_path / "indexed", indexed))

    assert (indexed_data.physical, indexed_data.verification) == (
        legacy_data.physical,
        legacy_data.verification,
    )
    assert indexed_data.physical.die_area_um2 == 420000.0


def _harden_metrics_workspace(tmp_path, metrics: list[dict]) -> SimpleNamespace:
    names = {("harden", "ecc"): "21_harden_ecc", ("drc", "ecc"): "14_drc_ecc"}
    ws = _make_flow_workspace(tmp_path, names)
    _write_json(
        Path(ws.directory) / "21_harden_ecc" / "analysis" / "qor_metrics.json",
        {"metrics": metrics},
    )
    return ws


def test_combinational_cell_count_uses_explicit_sequential_with_cts_buffers_and_clocked_macro(
    tmp_path,
):
    ws = _harden_metrics_workspace(
        tmp_path,
        [
            {"id": "Instances.total.num", "value": 116},
            {"id": "Instances.logic.num", "value": 115},
            {"id": "Instances.clock.num", "value": 16},
            {"id": "Instances.macros.num", "value": 1},
            {"id": "cts_buffer_count", "value": 5},
            {"id": "sequential_cells", "value": 10},
        ],
    )

    data = collect_workspace_report(ws)

    assert data.physical.instance_count == 116
    assert data.physical.sequential_cell_count == 10
    assert data.physical.combinational_cell_count == 105
    assert data.clock.clock_cell_count == 16

    seq_prov = [p for p in data.provenance if p.metric == "Sequential Cell Count"]
    comb_prov = [p for p in data.provenance if p.metric == "Combinational Cell Count"]
    assert len(seq_prov) == 1
    assert seq_prov[0].status == "VERIFIED"
    assert seq_prov[0].stage == "harden"
    assert seq_prov[0].source_metric_id == "sequential_cells"
    assert len(comb_prov) == 1
    assert comb_prov[0].status == "DERIVED"
    assert comb_prov[0].stage == "harden"
    assert comb_prov[0].source_metric_id == "Instances.logic.num-sequential_cells"
    assert comb_prov[0].value == 105


def test_cell_counts_unavailable_with_only_clock_and_logic_metrics(tmp_path):
    ws = _harden_metrics_workspace(
        tmp_path,
        [
            {"id": "Instances.total.num", "value": 116},
            {"id": "Instances.logic.num", "value": 115},
            {"id": "Instances.clock.num", "value": 16},
            {"id": "Instances.macros.num", "value": 1},
            {"id": "cts_buffer_count", "value": 5},
        ],
    )

    data = collect_workspace_report(ws)

    assert data.physical.sequential_cell_count is None
    assert data.physical.combinational_cell_count is None
    assert data.clock.clock_cell_count == 16

    provenance_metrics = {p.metric for p in data.provenance}
    assert "Sequential Cell Count" not in provenance_metrics
    assert "Combinational Cell Count" not in provenance_metrics
    assert "Sequential / Comb. Cells" not in format_text_report(data)


def test_combinational_cell_count_prefers_explicit_metric_over_derived(tmp_path):
    ws = _harden_metrics_workspace(
        tmp_path,
        [
            {"id": "Instances.logic.num", "value": 115},
            {"id": "Instances.clock.num", "value": 16},
            {"id": "sequential_cells", "value": 10},
            {"id": "combinational_cells", "value": 100},
        ],
    )

    data = collect_workspace_report(ws)

    assert data.physical.sequential_cell_count == 10
    assert data.physical.combinational_cell_count == 100

    comb_prov = [p for p in data.provenance if p.metric == "Combinational Cell Count"]
    assert len(comb_prov) == 1
    assert comb_prov[0].status == "VERIFIED"
    assert comb_prov[0].source_metric_id == "combinational_cells"


def test_combinational_cell_count_unavailable_across_stages_or_invalid_range(tmp_path):
    names = {
        ("placement", "dreamplace"): "06_placement_dreamplace",
        ("cts", "ecc"): "09_cts_ecc",
        ("drc", "ecc"): "14_drc_ecc",
        ("harden", "ecc"): "21_harden_ecc",
    }
    cross_ws = _make_flow_workspace(tmp_path / "cross_stage", names)
    _write_json(
        Path(cross_ws.directory) / "06_placement_dreamplace" / "analysis" / "qor_metrics.json",
        {"metrics": [{"id": "Instances.logic.num", "value": 1000}]},
    )
    _write_json(
        Path(cross_ws.directory) / "09_cts_ecc" / "analysis" / "qor_metrics.json",
        {"metrics": [{"id": "sequential_cells", "value": 250}]},
    )

    cross_data = collect_workspace_report(cross_ws)

    assert cross_data.physical.sequential_cell_count == 250
    assert cross_data.physical.combinational_cell_count is None
    assert not any(p.metric == "Combinational Cell Count" for p in cross_data.provenance)

    invalid_ws = _harden_metrics_workspace(
        tmp_path / "invalid_range",
        [
            {"id": "Instances.logic.num", "value": 50},
            {"id": "sequential_cells", "value": 60},
        ],
    )

    invalid_data = collect_workspace_report(invalid_ws)

    assert invalid_data.physical.sequential_cell_count == 60
    assert invalid_data.physical.combinational_cell_count is None
    assert not any(p.metric == "Combinational Cell Count" for p in invalid_data.provenance)
