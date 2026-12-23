import json

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.feature_evidence import route_values, select_dr, wire_scale
from chipcompiler.tools.ecc.metrics import build_step_metrics


def make_step(tmp_path, name):
    ws = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    step = build_step(
        workspace=ws,
        step_name=name,
        input_def=tmp_path / "gcd.def",
        input_verilog=tmp_path / "gcd.v",
    )
    build_step_space(step)
    return ws, step


def records(ws, step):
    assert build_step_metrics(ws, step) is not None
    payload = json.loads(step.analysis.qor_metrics.read_text())
    return {m["id"]: m for m in payload["metrics"]}


@pytest.mark.parametrize(
    ("dbu", "expected"), [(1000, 20), (2000, 10), (None, None), (0, None), ("20%", None)]
)
def test_placement_units(tmp_path, dbu, expected):
    ws, step = make_step(tmp_path, "placement")
    assert step.feature.db is not None
    step.feature.db.write_text(json.dumps({"Design Layout": {"design_dbu": dbu}}))
    assert step.feature.map is not None
    step.feature.map.write_text(
        json.dumps({"Wirelength": dict.fromkeys(["HPWL", "FLUTE", "GRWL"], 20000)})
    )
    result = records(ws, step)
    for name in ("place_hpwl", "place_flute_wirelength", "place_grwl"):
        if expected is None:
            assert name not in result
        else:
            assert result[name]["value"] == expected
            assert result[name]["source"]["dbu_source"]["path"] == "feature/placement.db.json"


def test_explicit_wire_scale():
    assert wire_scale({"unit": "um"}, 2000) == 1
    assert wire_scale({"dbu_per_micron": 2000}, None) == 0.0005
    assert wire_scale({"dbu_per_micron": 1000}, 2000) is None
    for invalid in (0, -1, True, None, float("nan")):
        assert wire_scale({"dbu_per_micron": invalid}, 1000) is None


@pytest.mark.parametrize(
    ("payload", "value", "selector"),
    [
        ({"violation_count": 12, "violations": []}, 12, "/violation_count"),
        ({"violation_count": 0}, 0, "/violation_count"),
        ({"violations": []}, 0, "/violations"),
        ({"lvs": {"violations": [{}]}}, 1, "/lvs/violations"),
        ({"violations": [], "violations_truncated": True}, None, None),
        ({"violation_count": -1, "violations": []}, None, None),
        ({"violations": [], "sampled": True}, None, None),
    ],
)
def test_lvs_evidence(tmp_path, payload, value, selector):
    ws, step = make_step(tmp_path, "lvs")
    assert step.feature.step is not None
    step.feature.step.write_text(json.dumps(payload))
    result = records(ws, step)
    if value is None:
        assert "lvs_count" not in result
        return
    assert result["lvs_count"]["value"] == value
    source = result["lvs_count"]["source"]
    assert source["selector"] == selector
    if selector.endswith("/violations"):
        assert source["aggregation"] == "length"


def test_route_evidence(tmp_path):
    ws, step = make_step(tmp_path, "routing")
    rows = [{"iter": 5, "total_violation_num": 7}, {"iter": 2, "total_violation_num": 0}]
    route = {"DR": rows, "LA": {"total_overflow": 0}}
    final = select_dr(route)
    assert final is not None and final.selection == "legacy_max_iteration"
    assert "route_la_total_overflow" not in route_values(route)
    for extra in ({"total_violation_num": 0}, {"iter": 2}, {"iter": True}, None):
        assert select_dr({"DR": [*rows, extra]}) is None
    rows.append({"total_violation_num": 0})
    route.update(committed_dr_iter=5, stage_measured={"DR": True, "LA": True})
    assert step.feature.step is not None
    step.feature.step.write_text(json.dumps({"routing": route}))
    result = records(ws, step)
    violation = result["route_dr_total_violation_count"]
    assert violation["value"] == 7
    assert violation["source"]["selector"] == "/routing/DR/0/total_violation_num"
    assert result["route_la_total_overflow"]["value"] == 0
    assert records(ws, step) == result
    route["stage_measured"]["DR"] = False
    assert select_dr(route) is None


def test_run_actions_only_from_matched_def_pair(tmp_path):
    from chipcompiler.data import StateEnum
    from chipcompiler.engine.flow.workspace import FlowWorkspace
    from chipcompiler.tools.ecc.phase_actions import phase_actions

    ws, step = make_step(tmp_path, "legalization")
    step.input.def_ = tmp_path / "in.def"
    step.output.def_ = tmp_path / "out.def"
    assert step.input.def_ and step.output.def_
    prefix = "DESIGN test ;\nUNITS DISTANCE MICRONS 2000 ;\nCOMPONENTS 3 ;\n"
    step.input.def_.write_text(
        prefix
        + """- a INV + PLACED ( 1000 2000 ) N ;
- b TAP + FIXED ( 10 20 ) S ;
- c OLD + UNPLACED ;
END COMPONENTS
"""
    )
    step.output.def_.write_text(
        prefix
        + """- a INV2
   + PLACED ( 3000 0 ) N ;
- b TAP + FIXED ( 10 20 ) N ;
- d NEW + UNPLACED ;
END COMPONENTS
"""
    )
    flow = FlowWorkspace(ws)
    assert flow.save_step_flow_facts(step, StateEnum.Success, 1, 2, {})
    assert step.feature.step
    actions = json.loads(step.feature.step.read_text())["actions"]
    assert actions == {
        "input_def": "in.def",
        "output_def": "out.def",
        "dbu_per_micron": 2000,
        "added_instances": 1,
        "removed_instances": 1,
        "matched_instances": 2,
        "changed_masters": 1,
        "fixed_placement_changes": 1,
        "displacement_samples": 1,
        "displacement_max_um": 2,
        "displacement_p95_um": 2,
    }
    result = records(ws, step)
    assert result["legalization_displacement_p95_um"]["unit"] == "um"
    step.output.def_.write_text(prefix)
    assert phase_actions(step, tmp_path) == {"reason": "unsupported_or_incomplete_def"}
    assert records(ws, step) == result
    assert flow.save_step_flow_facts(step, StateEnum.Imcomplete, 1, 2, {})
    assert "actions" not in json.loads(step.feature.step.read_text())


@pytest.mark.parametrize(
    ("name", "fields", "key", "value"),
    [
        ("pre_floorplan", {}, "core_bounding_width", 12.5),
        ("macro_placement", {}, "macro_overlap_pairs", 2),
        ("post_floorplan", {}, "unplaced_io_pins", 1),
        ("preplace", {"actions": {"changed_masters": 2}}, "changed_masters", 2),
        ("placement", {}, "unplaced_std_cells", 1),
        ("diff_opt", {"actions": {"added_instances": 0}}, "added_instances", 0),
        ("diff_sizing", {"actions": {"accepted_count": 3}}, "accepted_count", 3),
        (
            "cts",
            {"cts": {"timing_quality": {"availability": "available", "target_unmet_count": 1}}},
            "target_unmet_count",
            1,
        ),
        ("legalization", {}, "std_cell_blocked_area", 0),
        ("timing_optimization", {"actions": {"changed_masters": 3}}, "changed_masters", 3),
        (
            "routing",
            {"routing": {"stage_measured": {"VR": True}, "VR": {"total_patch_num": 1}}},
            "vr_total_patch_num",
            1,
        ),
        ("filler", {"filler": {"inserted_count": 9}}, "inserted_count", 9),
        (
            "lvs",
            {
                "violation_count": 3,
                "connectivity": [{"connectivity": "Routing", "open": {"count": 2}}],
            },
            "routing_open_count",
            2,
        ),
        (
            "antenna_check",
            {"antenna_check": {"pins_missing_antenna_info": 1}},
            "pins_missing_antenna_info",
            1,
        ),
        ("emir", {"emir": {"em_summary": {"applicable": 3, "evaluated": 2}}}, "em_evaluated", 2),
    ],
)
def test_phase_results_repeatable_and_unrated(tmp_path, name, fields, key, value):
    ws, step = make_step(tmp_path, name)
    assert step.feature.db and step.feature.step
    step.feature.db.write_text(json.dumps({"Design Layout": {key: value, "placed_macros": 2}}))
    step.feature.step.write_text(json.dumps({"run": {"state": "Success"}, **fields}))
    result = records(ws, step)
    phase = result[f"{name}_{key}"]
    assert phase["analysis_group"] == f"{name}_phase_results"
    assert phase["value"] == value
    assert phase["rating"] == {"gate": False, "score": False, "trend": True}
    assert records(ws, step) == result


def test_malformed_evidence_not_treated_as_legacy():
    assert not route_values({"DR": [{"iter": 3, "total_violation_num": 0}], "stage_measured": None})
    assert not route_values({"LA": {"total_demand": 11}, "stage_measured": {"LA": False}})


def test_lvs_cache_verifies_selector(tmp_path):
    from chipcompiler.analysis.qor.loader import _evidence_problem

    ws, step = make_step(tmp_path, "lvs")
    assert step.feature.step and step.directory and step.analysis.qor_metrics
    step.feature.step.write_text('{"violation_count":0}')
    metric = records(ws, step)["lvs_count"]
    assert _evidence_problem(step.directory, step.analysis.qor_metrics, metric) is None
    metric["source"]["selector"] = "/violations"
    assert _evidence_problem(step.directory, step.analysis.qor_metrics, metric)


def test_yosys_missing_is_not_zero(tmp_path):
    from chipcompiler.tools.yosys import builder, metrics

    ws = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    step = builder.build_step(ws, "synthesis", None, tmp_path / "gcd.v")
    builder.build_step_space(step)
    assert step.feature.stat
    step.feature.stat.write_text('{"design":{"num_cells":0,"num_port_bits":7}}')
    result = metrics.build_step_metrics(ws, step)
    assert result and result.data == {"Tool": step.tool, "Cell number": 0, "Port number": 7}


def test_ir_net_absent_from_global_hotspots(tmp_path):
    from chipcompiler.tools.ecc.emir_artifacts import emir_feature_summary

    (tmp_path / "ir.rpt").write_text("0.7 1.0 VDD ( 1,2) MET2\n" * 25 + "0.01 0 VSS ( 3,4) MET3\n")
    data = emir_feature_summary(
        tmp_path, technology_is_synthetic=True, allow_unmapped_pg_pins=False
    )
    assert len(data["top_ir_hotspots"]) == 20
    assert [(r["net"], r["drop_mv"]) for r in data["ir_worst_nets"]] == [("VDD", 300), ("VSS", 10)]


def test_map_ignores_escaped_or_stale_local_db(tmp_path):
    from chipcompiler.analysis.qor.loader import _evidence_problem

    ws, step = make_step(tmp_path, "placement")
    assert step.directory and step.feature.db and step.feature.map and step.analysis.qor_metrics
    step.feature.map.write_text('{"Wirelength":{"HPWL":20000}}')
    step.feature.db.write_text('{"Design Layout":{"design_dbu":1000}}')
    hpwl = records(ws, step)["place_hpwl"]
    assert not _evidence_problem(step.directory, step.analysis.qor_metrics, hpwl)
    step.feature.db.write_text('{"Design Layout":{"design_dbu":2000}}')
    assert _evidence_problem(step.directory, step.analysis.qor_metrics, hpwl)
    external = tmp_path / "foreign.db.json"
    step.feature.db.rename(external)
    step.feature.db.symlink_to(external)
    assert "place_hpwl" not in records(ws, step)


def test_sizer_reports_ignore_old_files_and_separate_hold_actions(tmp_path):
    from chipcompiler.tools.ecc_sizer.measurements import SizerReports

    ws, step = make_step(tmp_path, "timing_optimization")
    assert step.directory and step.log.file
    directory = step.directory / "data/to"
    directory.mkdir(parents=True, exist_ok=True)
    header = "Cell name, Pin name, rtran, ftran, rslk, fslk\n"
    (directory / "before_tran.csv").write_text(header)
    step.log.file.write_text("[INFO RSZ-0032] Inserted 15 hold buffers.\n")
    reports = SizerReports(step, directory)
    reports.collect_slew()
    reports.collect_hold()
    assert not reports.values
    (directory / "before_tran.csv").write_text(
        header + "Cell type: INV a/X pin direction: input max tran vio: 2 1\n"
        "now cell type: INV now cell name: a\n"
    )
    (directory / "after_tran.csv").write_text(header)
    with step.log.file.open("a") as f:
        f.write("[INFO RSZ-0032] Inserted 33 hold buffers.\n")
    reports.collect_slew()
    reports.collect_hold()
    reports.publish()
    result = records(ws, step)
    assert {key: value["value"] for key, value in result.items() if "_sizer_" in key} == {
        "timing_optimization_sizer_before_slew_violating_pins": 1,
        "timing_optimization_sizer_after_slew_violating_pins": 0,
        "timing_optimization_sizer_hold_buffers_inserted": 33,
    }


def test_diff_opt_requires_terminal_commit(tmp_path):
    from chipcompiler.tools.ecc.phase_actions import phase_actions

    _, step = make_step(tmp_path, "diff_opt")
    assert step.directory
    directory = step.directory / "data/diff_opt"
    directory.mkdir(parents=True, exist_ok=True)
    summary = {
        "flow_kind": "diff_opt",
        "status": "ok",
        "legal": True,
        "commit": {"status": "accepted", "requested_action_count": 5, "accepted_action_count": 3},
    }
    (directory / "diff_opt_flow_summary.json").write_text(json.dumps(summary))
    assert "buffer_actions_accepted" not in phase_actions(step, tmp_path)
    (directory / "diff_opt_summary.json").write_text(json.dumps(summary))
    assert phase_actions(step, tmp_path)["buffer_actions_accepted"] == 3


def test_phase_actions_reads_published_gzip_debug_summaries(tmp_path):
    from chipcompiler.engine.step.artifact_publication import publish_step_artifacts
    from chipcompiler.tools.ecc.phase_actions import phase_actions

    _, diff_opt_step = make_step(tmp_path / "opt", "diff_opt")
    assert diff_opt_step.directory
    opt_dir = diff_opt_step.directory / "data/diff_opt"
    opt_dir.mkdir(parents=True, exist_ok=True)
    (opt_dir / "diff_opt_summary.json").write_text(
        json.dumps(
            {
                "flow_kind": "diff_opt",
                "status": "ok",
                "legal": True,
                "commit": {
                    "status": "accepted",
                    "requested_action_count": 4,
                    "accepted_action_count": 2,
                },
            }
        )
    )
    publish_step_artifacts(diff_opt_step)
    assert not (opt_dir / "diff_opt_summary.json").exists()
    opt_actions = phase_actions(diff_opt_step, tmp_path / "opt")
    assert opt_actions["buffer_actions_accepted"] == 2
    assert opt_actions["summary"] == "feature/debug/diff_opt/diff_opt_summary.json.gz"

    _, diff_sizing_step = make_step(tmp_path / "sizing", "diff_sizing")
    assert diff_sizing_step.directory
    sizing_dir = diff_sizing_step.directory / "data/diff_sizing"
    sizing_dir.mkdir(parents=True, exist_ok=True)
    (sizing_dir / "diff_sizing_summary.json").write_text(
        json.dumps(
            {
                "artifact": "diff_sizing",
                "artifact_version": 1,
                "status": "ok",
                "timing_rc_mode": "elmore",
                "sizing_commit": {"ok": True, "requested_count": 6, "accepted_count": 5},
            }
        )
    )
    publish_step_artifacts(diff_sizing_step)
    assert not (sizing_dir / "diff_sizing_summary.json").exists()
    sizing_actions = phase_actions(diff_sizing_step, tmp_path / "sizing")
    assert sizing_actions["accepted_count"] == 5
    assert sizing_actions["summary"] == "feature/debug/diff_sizing/diff_sizing_summary.json.gz"
