#!/usr/bin/env python
import json

import pytest

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.ecc import spef_io
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.metrics import (
    build_metrics_routing,
)


def test_ecc_metrics_extract_route_step_qor_metrics(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.ROUTING.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.step is not None
    step.feature.step.write_text(
        json.dumps(
            {
                "routing": {
                    "LA": {
                        "cut_via_num_map": {"1": 100, "2": 200},
                        "routing_demand_map": {"1": 500, "2": 750},
                        "routing_overflow_map": {"1": 2, "2": 0},
                        "routing_wire_length_map": {"1": 125.5, "2": 240.25},
                        "total_demand": 10431,
                        "total_overflow": 2,
                    },
                    "DR": [
                        {
                            "cut_via_num_map": {"1": 101, "2": 201},
                            "iter": 1,
                            "routing_patch_num_map": {"1": 4, "2": 5},
                            "routing_violation_num_map": {"1": 3, "2": 2},
                            "routing_wire_length_map": {"1": 130, "2": 245},
                            "total_patch_num": 48,
                            "total_via_num": 1477,
                            "total_violation_num": 5,
                            "total_wire_length": 5200.535,
                        },
                        {
                            "cut_via_num_map": {"1": 99, "2": 198},
                            "iter": 3,
                            "routing_patch_num_map": {"1": 1, "2": 3},
                            "routing_violation_num_map": {"1": 0, "2": 0},
                            "routing_wire_length_map": {"1": 126.5, "2": 241.75},
                            "total_patch_num": 46,
                            "total_via_num": 1470,
                            "total_violation_num": 0,
                            "total_wire_length": 5198.943,
                        },
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    metrics = build_metrics_routing(workspace, step)
    assert metrics is not None

    assert metrics.data["route_la_total_overflow"] == 2
    assert metrics.data["route_la_total_demand"] == 10431
    assert metrics.data["route_dr_total_violation_count"] == 0
    assert metrics.data["route_dr_total_patch_count"] == 46
    assert metrics.data["route_dr_total_wirelength"] == 5198.943
    assert metrics.data["route_dr_total_via_count"] == 1470
    assert metrics.data["route_layer_metrics"] == {
        "schema_version": 1,
        "source_file": str(step.feature.step),
        "final_dr_iteration": 3,
        "layers": [
            {
                "layer": "1",
                "layer_index": 1,
                "la": {
                    "demand": 500,
                    "overflow": 2,
                    "wirelength": 125.5,
                    "via_count": 100,
                },
                "dr": {
                    "wirelength": 126.5,
                    "via_count": 99,
                    "violation_count": 0,
                    "patch_count": 1,
                },
            },
            {
                "layer": "2",
                "layer_index": 2,
                "la": {
                    "demand": 750,
                    "overflow": 0,
                    "wirelength": 240.25,
                    "via_count": 200,
                },
                "dr": {
                    "wirelength": 241.75,
                    "via_count": 198,
                    "violation_count": 0,
                    "patch_count": 3,
                },
            },
        ],
    }

    assert step.analysis.qor_metrics is not None
    records = {
        record["id"]: record
        for record in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["metrics"]
    }
    assert records["route_la_total_overflow"]["value"] == 2
    assert records["route_dr_total_violation_count"]["value"] == 0
    assert records["route_dr_total_wirelength"]["value"] == 5198.943
    assert "route_layer_metrics" not in records
    details = {
        detail["id"]: detail
        for detail in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["details"]
    }
    assert details["route_layer_metrics"]["presentation"] == "layer_table"
    assert details["route_layer_metrics"]["feature_source"]["path"] == "feature/routing.step.json"
    assert step.analysis.qor_hotspots is not None
    hotspots = json.loads(step.analysis.qor_hotspots.read_text(encoding="utf-8"))
    hotspot_records = {record["metric_id"]: record for record in hotspots["hotspots"]}
    assert hotspot_records["route_la_total_overflow"] == {
        "kind": "routing_overflow",
        "severity": "critical",
        "metric_id": "route_la_total_overflow",
        "display_name": "Route LA Overflow",
        "value": 2,
        "unit": "count",
        "category": "routability_physical",
        "source": {
            "kind": "feature",
            "path": "feature/routing.step.json",
            "selector": "/routing/LA/total_overflow",
        },
        "description": "Route layer assignment overflow is present.",
    }
    assert "route_dr_total_violation_count" not in hotspot_records


def test_ecc_metrics_qor_summary_lists_missing_supported_route_metrics(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.ROUTING.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.db is not None
    step.feature.db.write_text(
        json.dumps({"Nets": {"wire_len": 5198.943, "num_via": 1470}}),
        encoding="utf-8",
    )

    metrics = build_metrics_routing(workspace, step)
    assert metrics is not None

    assert metrics is not None
    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert [item["metric_id"] for item in summary["missing_metrics"]] == [
        "route_dr_total_violation_count",
        "route_dr_total_patch_count",
        "route_dr_total_wirelength",
        "route_dr_total_via_count",
        "route_la_total_overflow",
        "route_la_total_demand",
    ]


def test_ecc_metrics_extract_rcx_output_completeness(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.RCX.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.output.dir is not None
    existing_spef = [
        step.output.dir / "gcd_Cbest_125C.spef",
        step.output.dir / "gcd_Cworst_125C.spef",
    ]
    missing_spef = step.output.dir / "gcd_TYPICAL_25C.spef"
    existing_spef[0].write_text(
        """*SPEF \"IEEE 1481-1998\"
*C_UNIT 1.0 PF
*R_UNIT 1.0 KOHM
*D_NET net_a 0.75
*CAP
1 net_a:1 0.25
2 net_a:1 net_a:2 0.50
*RES
1 net_a:1 net_a:2 2.0
*END
""",
        encoding="utf-8",
    )
    existing_spef[1].write_text(
        """*SPEF \"IEEE 1481-1998\"
*C_UNIT 1.0 FF
*R_UNIT 1.0 OHM
*D_NET net_b 15.0
*CAP
1 net_b:1 5.0
2 net_b:1 net_b:2 10.0
*RES
1 net_b:1 net_b:2 20.0
*END
""",
        encoding="utf-8",
    )
    step.output.spef = [*existing_spef, missing_spef]
    assert step.output.def_ is not None
    step.output.def_.write_text("def", encoding="utf-8")
    assert step.output.gds is not None
    step.output.gds.write_text("gds", encoding="utf-8")

    assert ecc_metrics.save_rcx_spef_feature_facts(workspace, step)
    for spef_path in existing_spef:
        spef_path.unlink()
    metrics = ecc_metrics.build_metrics_rcx(workspace, step)
    assert metrics is not None

    assert metrics.data["rcx_spef_file_count"] == 2
    assert metrics.data["rcx_expected_corner_count"] == 3
    assert metrics.data["rcx_missing_corner_count"] == 1
    assert metrics.data["rcx_spef_parse_failure_count"] == 0
    assert metrics.data["rcx_worst_total_capacitance_ff"] == 750
    assert metrics.data["rcx_worst_coupling_capacitance_ff"] == 500
    assert metrics.data["rcx_worst_total_resistance_ohm"] == 2000
    assert metrics.data["rcx_output_def_exists"] == 1
    assert metrics.data["rcx_output_gds_exists"] == 1
    assert step.analysis.qor_metrics is not None
    records = {
        record["id"]: record
        for record in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["metrics"]
    }
    assert records["rcx_spef_file_count"]["value"] == 2
    assert records["rcx_missing_corner_count"]["value"] == 1
    assert records["rcx_output_def_exists"]["analysis_group"] == "rcx_output_artifacts"
    assert records["rcx_output_def_exists"]["rating"] == {
        "gate": False,
        "score": False,
        "trend": True,
    }
    assert records["rcx_output_gds_exists"]["rating"]["score"] is False
    assert records["rcx_worst_total_capacitance_ff"]["source"] == {
        "kind": "feature",
        "path": "feature/rcx.step.json",
        "selector": "/rcx/signoff_metrics/parasitic_envelope/worst_total_capacitance_ff",
    }
    details = {
        detail["id"]: detail
        for detail in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["details"]
    }
    rcx_detail = details["rcx_electrical_corner_metrics"]
    assert rcx_detail["presentation"] == "rcx_spef_corner_table"
    assert rcx_detail["feature_source"] == {
        "kind": "feature",
        "path": "feature/rcx.step.json",
        "selector": "/rcx/signoff_metrics",
    }
    assert rcx_detail["summary"]["coverage"] == {
        "status": "incomplete",
        "expected_count": 3,
        "available_count": 2,
        "missing_count": 1,
        "unparseable_count": 0,
        "missing_corners": ["TYPICAL_25C"],
        "unparseable_corners": [],
    }
    assert records["rcx_missing_corner_count"]["source"] == {
        "kind": "feature",
        "path": "feature/rcx.step.json",
        "selector": "/rcx/signoff_metrics/coverage/missing_count",
    }
    assert step.feature.step is not None
    rcx_feature = json.loads(step.feature.step.read_text(encoding="utf-8"))
    assert rcx_feature["rcx"]["electrical_summary"] == {
        "schema_version": 1,
        "parsed_corner_count": 2,
        "parse_failure_count": 0,
        "corners": [
            {
                "corner": "Cbest_125C",
                "net_count": 1,
                "ground_capacitance_count": 1,
                "ground_capacitance_ff": 250,
                "coupling_capacitance_count": 1,
                "coupling_capacitance_ff": 500,
                "total_capacitance_ff": 750,
                "resistance_count": 1,
                "total_resistance_ohm": 2000,
            },
            {
                "corner": "Cworst_125C",
                "net_count": 1,
                "ground_capacitance_count": 1,
                "ground_capacitance_ff": 5,
                "coupling_capacitance_count": 1,
                "coupling_capacitance_ff": 10,
                "total_capacitance_ff": 15,
                "resistance_count": 1,
                "total_resistance_ohm": 20,
            },
        ],
        "parse_failures": [],
        "worst_total_capacitance_ff": 750,
        "worst_coupling_capacitance_ff": 500,
        "worst_total_resistance_ohm": 2000,
    }


@pytest.mark.parametrize("corrupt_deflate", [False, True])
def test_ecc_metrics_blocks_invalid_rcx_spef_electrical_data(tmp_path, corrupt_deflate):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.RCX.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.output.dir is not None
    spef_path = step.output.dir / "gcd_Cbest_125C.spef"
    if corrupt_deflate:
        spef_path = spef_path.with_suffix(".spef.gz")
        spef_path.write_bytes(b"\x1f\x8b\x08" + b"\x00" * 7 + b"\x07")
    else:
        spef_path.write_text(
            """*SPEF \"IEEE 1481-1998\"
*C_UNIT 1.0 FF
*R_UNIT 1.0 OHM
*D_NET net_a 1.0
*CAP
invalid cap record
*END
""",
            encoding="utf-8",
        )
    step.output.spef = [spef_path]

    assert ecc_metrics.save_rcx_spef_feature_facts(workspace, step)
    metrics = ecc_metrics.build_metrics_rcx(workspace, step)
    assert metrics is not None

    assert metrics.data["rcx_spef_parse_failure_count"] == 1
    assert "rcx_worst_total_capacitance_ff" not in metrics.data
    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["quality_status"] == "blocked"
    assert {gate["id"]: gate["state"] for gate in summary["gates"]} == {
        "qor.rcx.corner_coverage": "failed",
        "qor.rcx.spef_parse_health": "failed",
    }


@pytest.mark.parametrize(
    "case", ["valid", "corrupt", "symlink", "size", "missing_entry", "spef_symlink"]
)
def test_rcx_feature_facts_never_rescan_when_summary_present(tmp_path, monkeypatch, case):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    step = build_step(workspace, StepEnum.RCX.value, None, None)
    build_step_space(step)
    assert step.output.dir and step.feature.dir and step.feature.step
    paths = [step.output.dir / f"gcd_{corner}.spef" for corner in ("best", "worst")]
    for index, path in enumerate(paths, 1):
        path.write_text(
            "*SPEF header\n*C_UNIT 1 FF\n*R_UNIT 1 OHM\n"
            f"*D_NET n {index}\n*CAP\n1 n {index}\n*RES\n1 n m 3.123456\n*END\n"
        )
    step.output.spef = paths
    assert ecc_metrics.save_rcx_spef_feature_facts(workspace, step)
    legacy = json.loads(step.feature.step.read_text())["rcx"]
    step.feature.step.unlink()
    corners = [
        {
            **values,
            "file": p.name,
            "stem": p.stem,
            "compressed": False,
            "size_bytes": p.stat().st_size,
        }
        for p, values in zip(paths, legacy["electrical_summary"]["corners"], strict=True)
    ]
    summary = step.feature.dir / "rcx_summary.json"
    if case == "missing_entry":
        corners.pop()
    summary.write_text(json.dumps({"schema_version": 1, "design": "gcd", "corners": corners}))
    if case == "corrupt":
        summary.write_text("{")
    elif case == "symlink":
        original = summary.rename(summary.with_suffix(".orig"))
        summary.symlink_to(original)
    elif case == "spef_symlink":
        original = paths[-1].rename(paths[-1].with_suffix(".orig"))
        paths[-1].symlink_to(original)
    elif case == "size":
        paths[-1].write_text("truncated")

    monkeypatch.setattr(spef_io, "read_spef_electrical_summary", lambda _: pytest.fail("SPEF scan"))
    assert ecc_metrics.save_rcx_spef_feature_facts(workspace, step)
    actual = json.loads(step.feature.step.read_text())["rcx"]
    if case == "valid":
        assert actual == legacy
        return
    failures = (
        [{"corner": c, "reason": "invalid_rcx_summary"} for c in ("best", "worst")]
        if case in ("corrupt", "symlink")
        else [{"corner": "worst", "reason": "invalid_spef"}]
    )
    assert actual["electrical_summary"]["parse_failures"] == failures
    assert actual["signoff_metrics"]["coverage"]["unparseable_count"] == len(failures)
    expected_corners = legacy["electrical_summary"]["corners"][: -len(failures)]
    assert actual["electrical_summary"]["corners"] == expected_corners
