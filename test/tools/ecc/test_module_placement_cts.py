import json

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.metrics import (
    build_metrics_cts,
    build_metrics_placement,
)


def test_ecc_metrics_extract_place_map_qor_metrics(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.PLACEMENT.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.db is not None
    step.feature.db.write_text(json.dumps({"Design Layout": {"design_dbu": 1000}}))
    egr_union_csv = tmp_path / "place_egr_union_overflow.csv"
    egr_union_csv.write_text("0,1\n2,3\n", encoding="utf-8")
    cell_density_csv = tmp_path / "place_allcell_density.csv"
    cell_density_csv.write_text("0,0.5\n1,invalid\n", encoding="utf-8")
    pin_density_csv = tmp_path / "place_allcell_pin_density.csv"
    pin_density_csv.write_text("0,2\n4,6\n", encoding="utf-8")
    margin_union_csv = tmp_path / "place_union_margin.csv"
    margin_union_csv.write_text("10,20\n30,40\n", encoding="utf-8")
    assert step.feature.map is not None
    step.feature.map.write_text(
        json.dumps(
            {
                "Wirelength": {
                    "HPWL": 3880214,
                    "GRWL": 4509000,
                    "FLUTE": 4562638,
                },
                "Congestion": {
                    "map": {
                        "egr": {"union": str(egr_union_csv)},
                    },
                    "overflow": {
                        "total": {"union": 13},
                        "max": {"union": 3},
                    },
                    "utilization": {
                        "rudy": {"max": {"union": 0.004728000145405531}},
                        "lutrudy": {"max": {"union": 0.005274999886751175}},
                    },
                },
                "Density": {
                    "cell": {"allcell_density": str(cell_density_csv)},
                    "pin": {"allcell_pin_density": str(pin_density_csv)},
                    "margin": {"union": str(margin_union_csv)},
                },
            }
        ),
        encoding="utf-8",
    )

    metrics = build_metrics_placement(workspace, step)
    assert metrics is not None

    assert metrics.data["HPWL"] == 3880.214
    assert metrics.data["GRWL"] == 4509
    assert metrics.data["FLUTE"] == 4562.638
    assert metrics.data["place_congestion_egr_overflow_total"] == 13
    assert metrics.data["place_congestion_egr_overflow_max"] == 3
    assert metrics.data["place_rudy_utilization_max"] == 0.004728000145405531
    assert metrics.data["place_lutrudy_utilization_max"] == 0.005274999886751175
    map_records = {
        (record["group"], record["metric"], record.get("direction")): record
        for record in metrics.data["place_map_metrics"]["maps"]
    }
    assert metrics.data["place_map_metrics"]["source_file"] == str(step.feature.map)
    assert map_records[("congestion", "egr", "union")] == {
        "group": "congestion",
        "metric": "egr",
        "direction": "union",
        "source_file": str(egr_union_csv),
        "available": True,
        "row_count": 2,
        "column_count": 2,
        "value_count": 4,
        "nonzero_count": 3,
        "nonzero_ratio": 0.75,
        "max": 3,
        "top_5_percent_average": 3,
        "high_bin_threshold": 2.7,
        "high_bin_count": 1,
        "high_bin_ratio": 0.25,
    }
    assert map_records[("cell", "allcell_density", None)]["value_count"] == 3
    assert map_records[("cell", "allcell_density", None)]["max"] == 1
    assert map_records[("pin", "allcell_pin_density", None)]["high_bin_count"] == 1
    assert map_records[("margin", "union", None)]["top_5_percent_average"] == 40

    assert step.analysis.qor_metrics is not None
    records = {
        record["id"]: record
        for record in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["metrics"]
    }
    assert records["place_hpwl"]["value"] == 3880.214
    assert records["place_grwl"]["value"] == 4509
    assert records["place_congestion_egr_overflow_total"]["value"] == 13
    assert records["place_lutrudy_utilization_max"]["value"] == 0.005274999886751175
    assert "place_map_metrics" not in records
    details = {
        detail["id"]: detail
        for detail in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["details"]
    }
    assert details["place_map_metrics"]["presentation"] == "place_map_summary"
    assert details["place_map_metrics"]["feature_source"]["path"] == "feature/placement.map.json"
    assert step.analysis.qor_hotspots is not None
    hotspots = json.loads(step.analysis.qor_hotspots.read_text(encoding="utf-8"))
    assert hotspots["schema_version"] == 3
    assert hotspots["tool"] == "ecc"
    assert hotspots["step"] == StepEnum.PLACEMENT.value
    hotspot_records = {record["metric_id"]: record for record in hotspots["hotspots"]}
    assert hotspot_records["place_congestion_egr_overflow_total"] == {
        "kind": "congestion",
        "severity": "warning",
        "metric_id": "place_congestion_egr_overflow_total",
        "display_name": "Place EGR Overflow Total",
        "value": 13,
        "unit": "count",
        "category": "routability_physical",
        "source": {
            "kind": "feature",
            "path": "feature/placement.map.json",
            "selector": "/Congestion/overflow/total/union",
        },
        "description": "Placement EGR overflow is present.",
    }
    assert hotspot_records["place_congestion_egr_overflow_max"]["value"] == 3


def test_ecc_metrics_extract_cts_extended_qor_metrics(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.CTS.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.step is not None
    step.feature.step.write_text(
        json.dumps(
            {
                "cts": {
                    "buffer_area": 8.4,
                    "buffer_num": 3,
                    "clock_path_max_buffer": 2,
                    "clock_path_min_buffer": 2,
                    "max_clock_wirelength": 97514,
                    "max_level_of_clock_tree": 2,
                    "total_clock_wirelength": 261677,
                    "timing_quality": {
                        "schema_version": 1,
                        "analysis_stage": "cts_fast_sta_post_optimization",
                        "availability": "available",
                        "clock_count": 2,
                        "target_unmet_count": 1,
                        "worst_optimized_skew_ns": 0.11,
                        "worst_max_insertion_latency_ns": 0.42,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    assert step.feature.db is not None
    step.feature.db.write_text(
        json.dumps({"Design Layout": {"design_dbu": 1000}}),
        encoding="utf-8",
    )
    assert step.analysis.dir is not None
    legacy_metrics = step.analysis.dir / "CTS_metrics.json"
    legacy_metrics.write_text("{}", encoding="utf-8")

    metrics = build_metrics_cts(workspace, step)
    assert metrics is not None

    # iCTS writes the clock wirelengths in database units (1000 per um here).
    assert (metrics.data["total_clock_wirelength"], metrics.data["max_clock_wirelength"]) == (
        261.677,
        97.514,
    )
    assert metrics.data["max_level_of_clock_tree"] == 2
    assert step.analysis.qor_metrics is not None
    records = {
        record["id"]: record
        for record in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["metrics"]
    }
    # Every feature selector resolves in the payload ecc-tools wrote.
    feature = json.loads(step.feature.step.read_text(encoding="utf-8"))
    selectors = [
        record["source"]["selector"]
        for record in records.values()
        if (record.get("source") or {}).get("kind") == "feature"
    ]
    assert selectors
    for selector in selectors:
        node = feature
        for part in selector.strip("/").split("/"):
            node = node[part]
    assert (records["clock_wirelength"]["value"], records["cts_clock_wirelength_max"]["value"]) == (
        261.677,
        97.514,
    )
    assert records["cts_clock_tree_max_level"]["value"] == 2
    assert records["cts_worst_optimized_skew_ns"] == {
        "id": "cts_worst_optimized_skew_ns",
        "display_name": "CTS Worst Optimized Skew Estimate",
        "value": 0.11,
        "unit": "ns",
        "category": "clock_robustness_dfm",
        "direction": "lower_is_better",
        "scope": "cts",
        "corner": None,
        "project_role": "trend",
        "step_role": "primary",
        "analysis_group": "cts_metrics",
        "rating": {"gate": False, "score": True, "trend": True},
        "confidence": "medium",
        "source": {
            "kind": "feature",
            "path": "feature/cts.step.json",
            "selector": "/cts/timing_quality/worst_optimized_skew_ns",
        },
    }
    assert records["cts_worst_max_insertion_latency_ns"] == {
        "id": "cts_worst_max_insertion_latency_ns",
        "display_name": "CTS Worst Max Insertion Latency Estimate",
        "value": 0.42,
        "unit": "ns",
        "category": "clock_robustness_dfm",
        "direction": "lower_is_better",
        "scope": "cts",
        "corner": None,
        "project_role": "trend",
        "step_role": "primary",
        "analysis_group": "cts_metrics",
        "rating": {"gate": False, "score": True, "trend": True},
        "confidence": "medium",
        "source": {
            "kind": "feature",
            "path": "feature/cts.step.json",
            "selector": "/cts/timing_quality/worst_max_insertion_latency_ns",
        },
    }
    details = {
        detail["id"]: detail
        for detail in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["details"]
    }
    assert details["cts_clock_skew_metrics"] == {
        "id": "cts_clock_skew_metrics",
        "presentation": "cts_clock_skew_table",
        "summary": {
            "schema_version": 1,
            "clock_count": 2,
            "target_unmet_count": 1,
            "worst_optimized_skew_ns": 0.11,
            "worst_max_insertion_latency_ns": 0.42,
        },
        "feature_source": {
            "kind": "feature",
            "path": "feature/cts.step.json",
            "selector": "/cts/timing_quality",
        },
    }
    assert records["clock_path_max_buffer"]["source"] == {
        "kind": "feature",
        "path": "feature/cts.step.json",
        "selector": "/cts/clock_path_max_buffer",
    }
    assert records["clock_path_min_buffer"]["source"] == {
        "kind": "feature",
        "path": "feature/cts.step.json",
        "selector": "/cts/clock_path_min_buffer",
    }


def test_ecc_metrics_omit_cts_clock_wirelength_without_design_dbu(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.CTS.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.step is not None
    step.feature.step.write_text(
        json.dumps(
            {
                "cts": {
                    "buffer_num": 3,
                    "max_clock_wirelength": 97514,
                    "total_clock_wirelength": 261677,
                }
            }
        ),
        encoding="utf-8",
    )

    metrics = build_metrics_cts(workspace, step)
    assert metrics is not None

    # Without the database unit the wirelengths cannot be given in um.
    assert {
        key: metrics.data.get(key)
        for key in ("buffer_num", "total_clock_wirelength", "max_clock_wirelength")
    } == {"buffer_num": 3, "total_clock_wirelength": None, "max_clock_wirelength": None}


def test_ecc_metrics_persists_structured_cts_timing_without_log(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.CTS.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.step is not None
    step.feature.step.write_text(json.dumps({"cts": {}}), encoding="utf-8")
    timing_quality = {
        "schema_version": 1,
        "analysis_stage": "cts_fast_sta_post_optimization",
        "availability": "available",
        "clock_count": 2,
        "clocks": [
            {
                "clock": "clk_a",
                "sink_count": 10,
                "target_skew_ns": 0.08,
                "initial_skew_ns": 0.12,
                "optimized_skew_ns": 0.06,
                "min_insertion_latency_ns": 0.11,
                "max_insertion_latency_ns": 0.31,
                "mean_insertion_latency_ns": 0.2,
                "target_met": True,
            },
            {
                "clock": "clk_b",
                "sink_count": 12,
                "target_skew_ns": 0.05,
                "initial_skew_ns": 0.04,
                "optimized_skew_ns": 0.07,
                "min_insertion_latency_ns": 0.13,
                "max_insertion_latency_ns": 0.42,
                "mean_insertion_latency_ns": 0.25,
                "target_met": False,
            },
        ],
        "worst_optimized_skew_ns": 0.07,
        "worst_max_insertion_latency_ns": 0.42,
        "target_unmet_count": 1,
    }

    assert ecc_metrics.save_cts_timing_feature_facts(step, timing_quality)
    metrics = build_metrics_cts(workspace, step)
    assert metrics is not None

    assert metrics.data["cts_worst_optimized_skew_ns"] == 0.07
    assert metrics.data["cts_worst_max_insertion_latency_ns"] == 0.42
    assert metrics.data["cts_skew_target_unmet_count"] == 1
    feature = json.loads(step.feature.step.read_text(encoding="utf-8"))
    assert feature["cts"]["timing_quality"] == timing_quality


def test_ecc_metrics_excludes_cts_metrics_without_feature_provenance(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.CTS.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    untraceable_feature = tmp_path / "untraceable_cts.step.json"
    untraceable_feature.write_text(
        json.dumps({"cts": {"buffer_num": 3}}),
        encoding="utf-8",
    )
    step.feature.step = untraceable_feature

    metrics = build_metrics_cts(workspace, step)
    assert metrics is not None

    assert "buffer_num" not in metrics.data
    # Even a caller supplying raw values directly cannot publish an external source.
    from chipcompiler.tools.ecc.metrics import save_step_metrics

    metrics.data["buffer_num"] = 3
    assert save_step_metrics(workspace, step, metrics)
    assert step.analysis.qor_metrics is not None
    payload = json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))
    assert payload["metrics"] == []
    assert payload["integrity"] == {
        "status": "incomplete",
        "invalid_metric_source_ids": ["cts_buffer_count"],
        "invalid_detail_ids": [],
    }
    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["analysis_status"] == "incomplete"
    assert summary["quality_status"] == "pass"
    assert {
        "metric_id": "cts_buffer_count",
        "reason": (
            "Metric cts_buffer_count resolved outside the current step feature "
            "directory and was rejected."
        ),
        "evidence": {
            "diagnosis": (
                "Metric cts_buffer_count resolved outside the current step feature "
                "directory and was rejected."
            ),
            "availability": "invalid_source",
        },
    } in summary["missing_metrics"]
