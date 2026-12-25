import json
import os

import pytest

from chipcompiler.analysis.quality.evidence import analyze_evidence


def test_dynamic_metric_units_and_area_roles(evidence_workspace):
    ws = evidence_workspace(
        {"placement": {}, "filler": {}},
        metrics={
            "placement": [
                {"id": "std_cell_area", "value": 38.5, "unit": "um^2"},
                {"id": "new_overflow", "value": 3, "unit": "count"},
                {"id": "new_overflow", "value": 3, "unit": "count"},
            ],
            "filler": [
                {"id": "std_cell_area", "value": 95, "unit": "um^2"},
                {"id": "filler_inserted_area_um2", "value": 40.25, "unit": "um^2"},
            ],
        },
        layouts={
            "placement": {"std_cell_demand_area": 35, "usable_row_area": 88},
            "filler": {"std_cell_demand_area": 50, "usable_row_area": 88},
        },
    )
    report = analyze_evidence(ws)
    assert report["stages"] == [
        {
            "step": "placement",
            "tool": "ecc",
            "metrics": {
                "std_cell_area": 38.5,
                "new_overflow": 3,
                "std_cell_demand_area": 35,
                "usable_row_area": 88,
            },
        },
        {
            "step": "filler",
            "tool": "ecc",
            "metrics": {
                "std_cell_area": 95,
                "filler_inserted_area_um2": 40.25,
                "std_cell_demand_area": 50,
                "usable_row_area": 88,
            },
        },
    ]
    assert report["units"] == {
        "std_cell_area": "um^2",
        "filler_inserted_area_um2": "um^2",
        "std_cell_demand_area": "um^2",
        "usable_row_area": "um^2",
        "new_overflow": "count",
    }
    assert not ws.issues


def test_invalid_units_and_conflicts_are_not_averaged(evidence_workspace):
    ws = evidence_workspace(
        {"placement": {}, "routing": {}},
        metrics={
            "placement": [
                {"id": "new", "value": 1, "unit": "mV"},
                {"id": "die_area", "value": -1, "unit": "um^2"},
                {"id": "false_count", "value": False, "unit": "count"},
                {"id": "place_hpwl", "value": 67, "unit": "s"},
                {"id": "invalid", "value": float("inf"), "unit": "uW"},
                {"id": "conflicting", "value": 0, "unit": "uW"},
                {"id": "conflicting", "value": 0, "unit": "mW"},
                {"id": "conflicting", "value": 0, "unit": "uW"},
                {"id": "", "value": 1, "unit": "uW"},
                {"id": "__proto__", "value": 1, "unit": "uW"},
                {"id": "constructor", "value": 1, "unit": "uW"},
                {"id": "/tmp/secret", "value": 1, "unit": "count"},
            ],
            "routing": [
                {"id": "new", "value": 1, "unit": "V"},
                {"id": "route_via_count", "value": 8, "unit": "count"},
                {"id": "route_via_count", "value": 9, "unit": "count"},
            ],
        },
    )
    report = analyze_evidence(ws)
    assert report["stages"] == [
        {"step": "placement", "tool": "ecc", "metrics": {"new": 1}},
        {"step": "routing", "tool": "ecc", "metrics": {}},
    ]
    assert report["units"] == {"new": "mV"}
    assert {"metric_invalid", "metric_conflict"} <= {i["code"] for i in ws.issues}
    assert "secret" not in json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("outcome", ["failed", "old", "generation", "tool", "version"])
def test_noncurrent_metrics_and_step_features_are_rejected(evidence_workspace, outcome):
    ws = evidence_workspace(
        {"drc": {"drc": {"number": 2}}},
        metrics={"drc": [{"id": "drc_count", "value": 2, "unit": "count"}]},
    )
    directory = ws.path / "drc"
    if outcome == "failed":
        ledger = ws.path / "home/flow.json"
        flow = json.loads(ledger.read_bytes())
        flow["steps"][0]["state"] = "Incomplete"
        ledger.write_text(json.dumps(flow))
    elif outcome == "generation":
        (directory / ".generations/head.json").write_text("{}")
    elif outcome == "old":
        request = directory / "req.json"
        request.write_text("{}")
        fs_time = request.stat().st_mtime_ns + 1_000_000_000
        os.utime(request, ns=(fs_time, fs_time))
    else:
        cache = directory / "analysis/qor_metrics.json"
        payload = json.loads(cache.read_bytes())
        payload["tool" if outcome == "tool" else "schema_version"] = "unsupported"
        cache.write_text(json.dumps(payload))

    result = analyze_evidence(ws)
    assert result["stages"] == [{"step": "drc", "tool": "ecc", "metrics": {}}]
    assert result["physical"]["drc"]["total"] == (2 if outcome in ("tool", "version") else None)


def test_routing_curve_distinguishes_adopted_and_final_artifacts(evidence_workspace):
    iterations = [
        {"iter": i, "total_violation_num": i + 2, "total_wire_length": i * 0.5, "total_via_num": i}
        for i in range(123)
    ]
    ws = evidence_workspace(
        {
            "routing": {
                "routing": {
                    "DR": iterations,
                    "stage_measured": {"DR": True},
                    "committed_dr_iter": 96,
                    "wirelength_unit": "um",
                }
            },
            "drc": {"drc": {"number": 1}},
        }
    )
    result = analyze_evidence(ws)["physical"]
    route = result["routing"]
    assert route["committedIteration"] == 96
    assert route["truncated"] is True
    assert route["iterations"][-2:] == [
        {"iteration": 96, "violations": 98, "wireUm": 48.0, "vias": 96},
        {"iteration": 122, "violations": 124, "wireUm": 61.0, "vias": 122},
    ]
    assert result["drc"]["total"] == 1


def test_zero_coverage_and_unmeasured_route_are_not_clean_evidence(evidence_workspace):
    ws = evidence_workspace(
        {
            "routing": {
                "routing": {
                    "stage_measured": {"DR": False},
                    "DR": [{"iter": 1, "total_violation_num": 0}],
                }
            },
            "antenna_check": {
                "antenna_check": {
                    "violation_count": 0,
                    "signal_net_count": 9,
                    "pins_with_gate_area": 0,
                    "skipped_segments": 8,
                }
            },
            "post_route_lec": {
                "lec": {"status": "timeout", "proven": False, "gate_verilog": "/tmp/secret"}
            },
        }
    )
    physical = analyze_evidence(ws)["physical"]
    assert physical["routing"] == {"committedIteration": None, "iterations": [], "truncated": False}
    assert physical["antenna"] == {
        "total": 0,
        "gatePins": 0,
        "signalNets": 9,
        "skippedSegments": 8,
        "missingPins": None,
    }
    assert physical["lec"] == {"status": "timeout", "proven": False}
    assert "antenna_coverage_unknown" in {item["code"] for item in ws.issues}


def test_clock_targets_and_power_scenarios_from_features(evidence_workspace):
    clock = {
        "clock": "ref_clk",
        "sink_count": 33,
        "initial_skew_ns": 0.7,
        "optimized_skew_ns": 0.2,
        "target_skew_ns": 0.15,
        "target_met": False,
    }
    ws = evidence_workspace(
        {
            "cts": {"cts": {"timing_quality": {"clock_count": 1, "clocks": [clock]}}},
            "power_analysis": {
                "corner": "nom",
                "rc": "wire",
                "temp": 19,
                "vcd_used": "/tmp/secret/trace.vcd",
                "total_uw": 0.94,
                "power_summary": {"dynamic_uw": 0.841, "leakage_uw": 0.1},
                "power_groups": [{"group": "clock_network", "total_uw": 0.1, "percent": 10.64}],
                "corners": [
                    {
                        "corner": "fast",
                        "rc": "min",
                        "temp": -21.5,
                        "power_summary": {"dynamic_uw": 11, "leakage_uw": 88},
                    }
                ],
            },
            "emir": {
                "emir": {
                    "technology_is_synthetic": True,
                    "exploratory": False,
                    "emir_em_violation_count": 0,
                    "emir_ir_drop_ratio": 0.2,
                    "emir_vdd_worst_drop_ratio": 0.03,
                    "emir_vss_worst_bounce_ratio": 0.2,
                    "em_summary": {"coverage_percent": 100},
                    "supply_coverage": {"coverage_percent": 89},
                }
            },
        }
    )
    result = analyze_evidence(ws)
    assert result["physical"]["clocks"] == [
        {
            "name": "ref_clk",
            "sinks": 33,
            "initialSkewNs": 0.7,
            "optimizedSkewNs": 0.2,
            "targetSkewNs": 0.15,
            "targetMet": False,
        }
    ]
    assert result["power"] == {
        "corner": "nom_19/wire",
        "activity": "vcd",
        "totalUw": 0.94,
        "dynamicUw": 0.841,
        "leakageUw": 0.1,
        "groups": [{"name": "clock_network", "totalUw": 0.1, "percent": 10.64}],
        "corners": [{"name": "fast_m21p5/min", "totalUw": 99, "dynamicUw": 11, "leakageUw": 88}],
        "emir": {
            "synthetic": True,
            "exploratory": False,
            "emViolations": 0,
            "irDropRatio": 0.2,
            "vddWorstDropRatio": 0.03,
            "vssWorstBounceRatio": 0.2,
            "emCoveragePercent": 100,
            "supplyCoveragePercent": 89,
        },
    }
    assert "secret" not in json.dumps(result)


def test_invalid_power_and_missing_model_do_not_default_to_zero(evidence_workspace):
    ws = evidence_workspace(
        {
            "power_analysis": {
                "vcd_used": None,
                "power_summary": {"dynamic_uw": False, "leakage_uw": -1},
            },
            "emir": {
                "emir": {
                    "technology_is_synthetic": 0,
                    "emir_ir_drop_ratio": float("nan"),
                    "em_summary": {"coverage_percent": 101},
                }
            },
        }
    )
    data = analyze_evidence(ws)["power"]
    assert data["activity"] == "default"
    assert data["totalUw"] is data["dynamicUw"] is data["leakageUw"] is None
    assert all(value is None for value in data["emir"].values())


def test_future_feature_schema_is_not_silently_reused(evidence_workspace):
    ws = evidence_workspace(
        {
            "power_analysis": {
                "schema_version": 2,
                "total_uw": 1234,
                "vcd_used": "wave.vcd",
            },
            "routing": {"run": {"state": "Incomplete"}, "routing": {"DR": [{"iter": 1}]}},
            "lvs": {"schema_version": 2, "violation_count": 0},
        }
    )
    result = analyze_evidence(ws)
    assert result["power"]["activity"] == "unknown"
    assert result["power"]["totalUw"] is None
    assert not result["physical"]["routing"]["iterations"]
    assert result["physical"]["lvs"]["total"] is None
    assert {i["code"] for i in ws.issues} == {"feature_version_unknown", "feature_unavailable"}


def test_legacy_summary_and_unmeasured_positions(evidence_workspace):
    ws = evidence_workspace(
        {"synthesis": {}, "lec@synthesis": {}, "placement": {}, "power_analysis": {}},
        metrics={
            "synthesis": [{"id": "load", "unit": "µA", "value": 25}],
            "placement": [{"id": "load", "unit": "µA", "value": 70}],
        },
    )
    (ws.path / "power_analysis/feature/power_summary.json").write_text(
        json.dumps({"schema_version": 1, "dynamic_uw": 91, "leakage_uw": 2.5})
    )
    result = analyze_evidence(ws)
    assert [(r["step"], r["metrics"].get("load")) for r in result["stages"]] == [
        ("synthesis", 25),
        ("lec@synthesis", None),
        ("placement", 70),
        ("power_analysis", None),
    ]
    assert result["power"]["totalUw"] == 93.5
    assert result["power"]["activity"] == "unknown"
    assert result["power"]["corner"] is None


def test_conflicting_lec_and_emir_do_not_look_verified(evidence_workspace):
    ws = evidence_workspace(
        {
            "post_route_lec": {"lec": {"status": "proven", "proven": False}},
            "emir": {"emir": {"emir_em_violation_count": 0, "em_summary": {"violations": 5}}},
        }
    )
    result = analyze_evidence(ws)
    assert result["physical"]["lec"] == {"status": "conflict", "proven": None}
    assert {i["code"] for i in ws.issues} == {"lec_status_conflict", "emir_count_conflict"}
