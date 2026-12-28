import csv
import json

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc import plot as ecc_plot
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.metrics import (
    build_metrics_drc,
    build_metrics_legalization,
    build_metrics_lvs,
)


def test_ecc_metrics_qor_summary_marks_blocking_lvs_violations(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.LVS.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.step is not None
    step.feature.step.write_text(
        json.dumps({"violations": [{"id": 1}, {"id": 2}]}),
        encoding="utf-8",
    )

    metrics = build_metrics_lvs(workspace, step)
    assert metrics is not None

    assert metrics is not None
    assert metrics.data["lvs_count"] == 2
    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["quality_status"] == "blocked"
    assert summary["gates"] == [
        {
            "id": "qor.lvs.clean",
            "title": "Final LVS clean",
            "state": "failed",
            "blocking": True,
            "metrics": [
                {
                    "id": "lvs_count",
                    "actual": 2,
                    "operator": "==",
                    "expected": 0,
                    "source": {
                        "kind": "feature",
                        "path": "feature/lvs.step.json",
                        "selector": "/violations",
                        "aggregation": "length",
                    },
                }
            ],
            "evidence": [
                {
                    "kind": "feature",
                    "path": "feature/lvs.step.json",
                    "selector": "/violations",
                    "aggregation": "length",
                }
            ],
        }
    ]


def test_ecc_metrics_qor_summary_marks_blocking_drc_violations(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.DRC.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.step is not None
    step.feature.step.write_text(
        json.dumps({"drc": {"number": 3}}),
        encoding="utf-8",
    )

    metrics = build_metrics_drc(workspace, step)
    assert metrics is not None

    assert metrics is not None
    assert step.analysis.qor_summary is not None
    assert step.analysis.qor_summary.exists()
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["quality_status"] == "blocked"
    assert summary["gates"] == [
        {
            "id": "qor.drc.clean",
            "title": "Final DRC clean",
            "state": "failed",
            "blocking": True,
            "metrics": [
                {
                    "id": "drc_count",
                    "actual": 3,
                    "operator": "==",
                    "expected": 0,
                    "source": {
                        "kind": "feature",
                        "path": "feature/drc.step.json",
                        "selector": "/drc/number",
                    },
                }
            ],
            "evidence": [
                {
                    "kind": "feature",
                    "path": "feature/drc.step.json",
                    "selector": "/drc/number",
                }
            ],
        }
    ]
    assert step.analysis.qor_hotspots is not None
    hotspots = json.loads(step.analysis.qor_hotspots.read_text(encoding="utf-8"))
    assert hotspots["hotspots"] == []


def test_ecc_metrics_emits_bounded_drc_rule_layer_qor_hotspots(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.DRC.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.step is not None
    step.feature.step.write_text(
        json.dumps(
            {
                "drc": {
                    "number": 99,
                    "distribution": {
                        "Antenna": {"layers": {"M1": {"number": 12}}},
                        "MinimumSpacing": {
                            "layers": {
                                "M3": {
                                    "number": 12,
                                    "violation_detail": [{"bbox": [1, 2, 3, 4]}],
                                },
                                "M4": {"number": 12},
                            }
                        },
                        "MinimumWidth": {"layers": {"M2": {"number": 11}}},
                        "Rule05": {"layers": {"M5": {"number": 10}}},
                        "Rule06": {"layers": {"M6": {"number": 9}}},
                        "Rule07": {"layers": {"M7": {"number": 8}}},
                        "Rule08": {"layers": {"M8": {"number": 7}}},
                        "Rule09": {"layers": {"M9": {"number": 6}}},
                        "Rule10": {"layers": {"M10": {"number": 5}}},
                        "Rule11": {"layers": {"M11": {"number": 4}}},
                        "Zero": {"layers": {"M12": {"number": 0}}},
                        "Invalid": {"layers": {"M13": {"number": "invalid"}}},
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    metrics = build_metrics_drc(workspace, step)
    assert metrics is not None

    assert metrics.data["drc_num"] == 99
    assert step.analysis.qor_hotspots is not None
    hotspots = json.loads(step.analysis.qor_hotspots.read_text(encoding="utf-8"))
    records = hotspots["hotspots"]
    assert [(record["metric_id"], record["value"]) for record in records] == [
        ("drc:Antenna:M1", 12),
        ("drc:MinimumSpacing:M3", 12),
        ("drc:MinimumSpacing:M4", 12),
        ("drc:MinimumWidth:M2", 11),
        ("drc:Rule05:M5", 10),
        ("drc:Rule06:M6", 9),
        ("drc:Rule07:M7", 8),
        ("drc:Rule08:M8", 7),
        ("drc:Rule09:M9", 6),
        ("drc:Rule10:M10", 5),
    ]
    assert records[1] == {
        "kind": "drc_rule_layer",
        "severity": "critical",
        "metric_id": "drc:MinimumSpacing:M3",
        "display_name": "Minimum Spacing - M3",
        "value": 12,
        "unit": "count",
        "category": "clock_robustness_dfm",
        "source": {
            "kind": "feature",
            "path": "feature/drc.step.json",
            "selector": "/drc/distribution/MinimumSpacing/layers/M3",
        },
        "description": "12 DRC violations: Minimum Spacing on M3.",
    }
    assert all("violation_detail" not in record and "bbox" not in record for record in records)
    assert step.analysis.qor_metrics is not None
    qor_metrics = json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))
    details = {detail["id"]: detail for detail in qor_metrics["details"]}
    assert details["drc_rule_layer_summary"] == {
        "id": "drc_rule_layer_summary",
        "presentation": "rule_layer_table",
        "summary": {
            "top_violations": [
                {
                    "metric_id": "drc:Antenna:M1",
                    "display_name": "Antenna - M1",
                    "value": 12,
                    "unit": "count",
                },
                {
                    "metric_id": "drc:MinimumSpacing:M3",
                    "display_name": "Minimum Spacing - M3",
                    "value": 12,
                    "unit": "count",
                },
                {
                    "metric_id": "drc:MinimumSpacing:M4",
                    "display_name": "Minimum Spacing - M4",
                    "value": 12,
                    "unit": "count",
                },
                {
                    "metric_id": "drc:MinimumWidth:M2",
                    "display_name": "Minimum Width - M2",
                    "value": 11,
                    "unit": "count",
                },
                {
                    "metric_id": "drc:Rule05:M5",
                    "display_name": "Rule05 - M5",
                    "value": 10,
                    "unit": "count",
                },
                {
                    "metric_id": "drc:Rule06:M6",
                    "display_name": "Rule06 - M6",
                    "value": 9,
                    "unit": "count",
                },
                {
                    "metric_id": "drc:Rule07:M7",
                    "display_name": "Rule07 - M7",
                    "value": 8,
                    "unit": "count",
                },
                {
                    "metric_id": "drc:Rule08:M8",
                    "display_name": "Rule08 - M8",
                    "value": 7,
                    "unit": "count",
                },
                {
                    "metric_id": "drc:Rule09:M9",
                    "display_name": "Rule09 - M9",
                    "value": 6,
                    "unit": "count",
                },
                {
                    "metric_id": "drc:Rule10:M10",
                    "display_name": "Rule10 - M10",
                    "value": 5,
                    "unit": "count",
                },
            ],
        },
        "feature_source": {
            "kind": "feature",
            "path": "feature/drc.step.json",
            "selector": "/drc/distribution",
        },
    }


def test_ecc_metrics_omits_missing_drc_and_legacy_legalization_values(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    drc_step = build_step(
        workspace=workspace,
        step_name=StepEnum.DRC.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(drc_step)
    assert drc_step.feature.step is not None
    drc_step.feature.step.write_text(json.dumps({"drc": {}}), encoding="utf-8")

    drc_metrics = build_metrics_drc(workspace, drc_step)
    assert drc_metrics is not None

    assert "drc_num" not in drc_metrics.data
    assert drc_step.analysis.qor_summary is not None
    drc_summary = json.loads(drc_step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert drc_summary["missing_metrics"] == [
        {
            "metric_id": "drc_count",
            "reason": (
                "Required field /drc/number is absent or non-numeric in "
                "feature/drc.step.json; metric drc_count was not produced."
            ),
            "evidence": {
                "source": {
                    "kind": "feature",
                    "path": "feature/drc.step.json",
                    "selector": "/drc/number",
                },
                "diagnosis": (
                    "Required field /drc/number is absent or non-numeric in "
                    "feature/drc.step.json; metric drc_count was not produced."
                ),
                "availability": "source_field_missing",
            },
        }
    ]

    legal_step = build_step(
        workspace=workspace,
        step_name="legalization",
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(legal_step)
    assert legal_step.feature.step is not None
    legal_step.feature.step.write_text(
        json.dumps({"legalization": {}}),
        encoding="utf-8",
    )

    legal_metrics = build_metrics_legalization(workspace, legal_step)
    assert legal_metrics is not None

    assert "total_movement" not in legal_metrics.data
    assert legal_step.analysis.qor_summary is not None
    legal_summary = json.loads(legal_step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert legal_summary["missing_metrics"] == []


def test_ecc_plot_drc_statis_accepts_path_statis_csv(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.DRC.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.db is not None
    assert step.feature.step is not None
    step.feature.db.write_text(
        json.dumps(
            {
                "Layers": {
                    "cut_layers": [],
                    "routing_layers": [
                        {"layer_name": "M1", "layer_order": 1},
                        {"layer_name": "M2", "layer_order": 2},
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    step.feature.step.write_text(
        json.dumps(
            {
                "drc": {
                    "number": 999,
                    "distribution": {
                        "short": {
                            "layers": {
                                "M1": {"number": 2},
                                "M2": {"number": 3},
                            }
                        },
                        "spacing": {
                            "layers": {
                                "M1": {"number": 5},
                                "M2": {"number": 7},
                            }
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    assert ecc_plot.ECCToolsPlot(workspace, step).plot_drc_statis() is True

    assert step.analysis.statis_csv is not None
    with open(step.analysis.statis_csv, newline="") as csvfile:
        assert list(csv.DictReader(csvfile)) == [
            {"Type": "short", "M1": "2", "M2": "3", "total": "5"},
            {"Type": "spacing", "M1": "5", "M2": "7", "total": "12"},
            {"Type": "total", "M1": "7", "M2": "10", "total": "17"},
        ]
