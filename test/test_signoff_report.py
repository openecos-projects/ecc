import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.engine.signoff import SignoffPackageCollector, generate_text_report
from chipcompiler.engine.signoff.report import (
    collect_workspace_report,
)
from chipcompiler.engine.signoff.report_text import format_text_report
from test.flow_fixture import current_flow_document, step_fields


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


@pytest.mark.parametrize(
    ("placement", "cts"),
    [
        (("placeopt", "05_placement_placeopt"), ("placeopt", "06_cts_placeopt")),
        (("dreamplace", "06_placement_dreamplace"), ("ecc", "09_cts_ecc")),
    ],
)
def test_combinational_cell_count_unavailable_across_stages(tmp_path, placement, cts):
    names = {
        ("placement", placement[0]): placement[1],
        ("cts", cts[0]): cts[1],
        ("drc", "ecc"): "drc_ecc",
        ("harden", "ecc"): "harden_ecc",
    }
    cross_ws = _make_flow_workspace(tmp_path / "cross_stage", names)
    _write_json(
        Path(cross_ws.directory) / placement[1] / "analysis" / "qor_metrics.json",
        {"metrics": [{"id": "Instances.logic.num", "value": 1000}]},
    )
    _write_json(
        Path(cross_ws.directory) / cts[1] / "analysis" / "qor_metrics.json",
        {"metrics": [{"id": "sequential_cells", "value": 250}]},
    )

    cross_data = collect_workspace_report(cross_ws)

    assert cross_data.physical.sequential_cell_count == 250
    assert cross_data.physical.combinational_cell_count is None
    assert not any(p.metric == "Combinational Cell Count" for p in cross_data.provenance)


def test_combinational_cell_count_unavailable_for_invalid_range(tmp_path):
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
