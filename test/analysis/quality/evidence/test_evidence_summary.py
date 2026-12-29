from pathlib import Path

from chipcompiler.analysis.quality.evidence import analyze_evidence


def test_history_uses_totals_without_opening_marker_or_layout_files(
    evidence_workspace, monkeypatch
):
    ws = evidence_workspace(
        {
            "placement": {},
            "routing": {
                "routing": {
                    "DR": [{"iter": 4, "total_violation_num": 3}],
                    "stage_measured": {"DR": True},
                    "committed_dr_iter": 4,
                }
            },
            "drc": {
                "drc": {"number": 400},
                "detail_artifact": "feature/drc_violations.json.gz",
            },
            "lvs": {
                "violation_count": 350,
                "violations_truncated": True,
                "violations": [{"type": "short"}],
                "detail_artifact": "feature/lvs_detail.json.gz",
            },
        },
        metrics={
            "placement": [{"id": "std_cell_area", "unit": "um^2", "value": 34}],
            "lvs": [{"id": "lvs_count", "unit": "count", "value": 1}],
        },
    )
    read = ws.read_bytes

    def only_summaries(path, **kwargs):
        requested = Path(path)
        assert not requested.name.endswith((".db.json", ".gz", ".gdisplay"))
        return read(path, **kwargs)

    monkeypatch.setattr(ws, "read_bytes", only_summaries)
    summary = analyze_evidence(ws, summary_only=True)
    assert summary["physical"]["routing"] == {
        "committedIteration": 4,
        "iterations": [],
        "truncated": True,
    }
    for key, total in (("drc", 400), ("lvs", 350)):
        part = summary["physical"][key]
        assert part["detail"] == "summary" and part["total"] == total
        assert not part["samples"] and not part["regions"] and not part["inspected"]
    assert ws.issues == [{"code": "metric_source_conflict", "source": "lvs_count", "step": "lvs"}]


def test_history_and_detailed_view_share_feature_validation(evidence_workspace):
    ws = evidence_workspace(
        {
            "drc": {
                "drc": {
                    "number": 0,
                    "distribution": {"x": {"layers": {"L": {"number": 1}}}},
                }
            },
            "antenna_check": {
                "antenna_check": {
                    "signal_net_count": 0,
                    "pins_with_gate_area": 0,
                    "violation_count": 0,
                },
            },
            "power_analysis": {
                "power_summary": {"dynamic_uw": 1.901, "leakage_uw": 0.1},
                "total_uw": 2.0,
            },
            "post_route_lec": {"lec": {"status": "proven", "proven": False}},
            "emir": {
                "emir": {
                    "technology_is_synthetic": True,
                    "emir_em_violation_count": 1,
                    "em_summary": {"violations": 0},
                }
            },
        },
        metrics={
            "power_analysis": [
                {"id": "power_analysis_dynamic_uw", "unit": "uW", "value": 19.01},
                {"id": "power_analysis_computed_total_uw", "unit": "uW", "value": 1.901 + 0.1},
            ],
            "emir": [{"id": "emir_technology_is_synthetic", "unit": "bool", "value": 0}],
        },
    )
    for summary_only in (True, False):
        ws.issues.clear()
        report = analyze_evidence(ws, summary_only=summary_only)
        assert report["physical"]["drc"]["detail"] == "conflict"
        assert report["power"]["emir"]["synthetic"] is True
        assert set(report["units"]) == {"power_analysis_computed_total_uw"}
        assert {issue["code"] for issue in ws.issues} == {
            "antenna_coverage_unknown",
            "emir_count_conflict",
            "lec_status_conflict",
            "metric_source_conflict",
            "violation_count_conflict",
        }
