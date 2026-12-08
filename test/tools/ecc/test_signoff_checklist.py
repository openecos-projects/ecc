import json
from typing import Any

import pytest

from chipcompiler.data import (
    Checklist,
    ChecklistState,
    EccAnalysis,
    EccFeature,
    EccOutput,
    EccReport,
    EccStep,
    OriginDesign,
    Parameters,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    StepMetrics,
    Workspace,
    WorkspaceStep,
)
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.tools.ecc.metrics import _quality_gates, build_qor_summary_payload
from chipcompiler.tools.ecc.signoff_checklist import (
    _flow_items,
    _lec_artifact_items,
    _step_artifact_items,
    _workspace_items,
    rebuild_home_checklist,
    refresh_step_checklist,
)
from chipcompiler.utility import file_digest
from test.flow_fixture import step_fields


def _record(metric_id, value, path="feature/step.json"):
    return {
        "id": metric_id,
        "value": value,
        "source": {"kind": "feature", "path": path, "selector": f"/{metric_id}"},
    }


def test_quality_gates_only_include_final_drc_lvs_rcx_and_sta(tmp_path):
    drc = WorkspaceStep(name=StepEnum.DRC.value, directory=tmp_path / "drc_ecc")
    drc_gates = _quality_gates(drc, [_record("drc_count", 0)])
    assert drc_gates == [
        {
            "id": "qor.drc.clean",
            "title": "Final DRC clean",
            "state": "pass",
            "blocking": True,
            "metrics": [
                {
                    "id": "drc_count",
                    "actual": 0,
                    "operator": "==",
                    "expected": 0,
                    "source": _record("drc_count", 0)["source"],
                }
            ],
            "evidence": [_record("drc_count", 0)["source"]],
        }
    ]

    lvs = WorkspaceStep(name=StepEnum.LVS.value, directory=tmp_path / "lvs_ecc")
    lvs_gates = _quality_gates(lvs, [_record("lvs_count", 0, "feature/lvs.step.json")])
    assert lvs_gates == [
        {
            "id": "qor.lvs.clean",
            "title": "Final LVS clean",
            "state": "pass",
            "blocking": True,
            "metrics": [
                {
                    "id": "lvs_count",
                    "actual": 0,
                    "operator": "==",
                    "expected": 0,
                    "source": _record("lvs_count", 0, "feature/lvs.step.json")["source"],
                }
            ],
            "evidence": [_record("lvs_count", 0, "feature/lvs.step.json")["source"]],
        }
    ]

    route = WorkspaceStep(name=StepEnum.ROUTING.value, directory=tmp_path / "routing_ecc")
    assert (
        _quality_gates(
            route,
            [
                _record("route_dr_total_violation_count", 4),
                _record("route_la_total_overflow", 9),
            ],
        )
        == []
    )


def test_lec_failure_blocks_export_for_both_lec_steps(monkeypatch, tmp_path):
    result = tmp_path / "lec-result.json"
    result.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        "chipcompiler.tools.lec_result.lec_result_status",
        lambda *args, **kwargs: "incomplete",
    )
    workspace = Workspace(directory=tmp_path)

    synthesis_item = _lec_artifact_items(workspace, StepEnum.LEC.value, result, None, None)[0]
    post_route_item = _lec_artifact_items(
        workspace, SkippableStepEnum.POST_ROUTE_LEC.value, result, None, None
    )[0]

    for item in (synthesis_item, post_route_item):
        assert item["state"] == "failed"
        assert item["policy"] == "block"
        assert item["blocked"] is True


def test_sta_quality_gates_require_all_corner_coverage_and_closure(tmp_path):
    feature_path = tmp_path / "sta_ecc" / "feature" / "sta.step.json"
    feature_path.parent.mkdir(parents=True)
    feature_path.write_text(
        json.dumps(
            {
                "sta": {
                    "signoff_metrics": {
                        "coverage": {"status": "pass"},
                        "setup": {"status": "blocked"},
                        "hold": {"status": "pass"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.STA.value,
        directory=tmp_path / "sta_ecc",
        feature=EccFeature(step=feature_path),
    )
    gates = {
        gate["id"]: gate
        for gate in _quality_gates(
            step,
            [
                _record("sta_setup_wns", -0.01),
                _record("sta_setup_tns", -1),
                _record("sta_setup_violation_count", 1),
                _record("sta_hold_wns", 0.1),
                _record("sta_hold_tns", 0),
                _record("sta_hold_violation_count", 0),
                _record("sta_max_transition_violation_count", 0),
                _record("sta_max_capacitance_violation_count", 0),
                _record("sta_max_fanout_violation_count", 0),
            ],
        )
    }
    assert gates["qor.sta.setup_closed"]["state"] == "failed"
    assert gates["qor.sta.hold_closed"]["state"] == "pass"
    assert gates["qor.sta.drv_clean"]["state"] == "pass"


def _drv_gate_state(tmp_path, drv_records):
    feature_path = tmp_path / "sta_ecc" / "feature" / "sta.step.json"
    feature_path.parent.mkdir(parents=True, exist_ok=True)
    feature_path.write_text(
        json.dumps({"sta": {"signoff_metrics": {"coverage": {"status": "pass"}}}}),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.STA.value,
        directory=tmp_path / "sta_ecc",
        feature=EccFeature(step=feature_path),
    )
    gates = {gate["id"]: gate for gate in _quality_gates(step, drv_records)}
    return gates["qor.sta.drv_clean"]


def test_sta_drv_gate_fails_on_any_violation_and_is_unknown_without_data(tmp_path):
    clean = [
        _record("sta_max_transition_violation_count", 0),
        _record("sta_max_capacitance_violation_count", 0),
        _record("sta_max_fanout_violation_count", 0),
    ]
    assert _drv_gate_state(tmp_path, clean)["state"] == "pass"

    violated = [_record("sta_max_capacitance_violation_count", 4), *clean[:1], clean[2]]
    gate = _drv_gate_state(tmp_path, violated)
    assert gate["state"] == "failed"
    assert gate["blocking"] is False

    # A missing count is unavailable (UNKNOWN), never pass.
    assert _drv_gate_state(tmp_path, clean[:2])["state"] == "unavailable"
    assert _drv_gate_state(tmp_path, [])["state"] == "unavailable"


def test_home_checklist_warns_on_failed_or_missing_sta_drv_gate(tmp_path):
    from chipcompiler.analysis.qor.gate_catalog import QOR_STEP_GATE_IDS
    from chipcompiler.tools.ecc.signoff_checklist import _quality_gate_items_from_summary

    assert "qor.sta.drv_clean" in QOR_STEP_GATE_IDS[StepEnum.STA.value]
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    sta_dir = tmp_path / "sta_ecc"
    summary_path = sta_dir / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True)

    def items(gates):
        summary_path.write_text(json.dumps({"schema_version": 4, "gates": gates}), encoding="utf-8")
        return {
            item["id"]: item
            for item in _quality_gate_items_from_summary(
                workspace,
                StepEnum.STA.value,
                sta_dir,
                summary_path,
                gate_ids=("qor.sta.drv_clean",),
            )
        }

    failed = items(
        [
            {
                "id": "qor.sta.drv_clean",
                "title": "STA DRV",
                "state": "failed",
                "blocking": False,
                "metrics": [
                    {
                        "id": "sta_max_transition_violation_count",
                        "actual": 8,
                        "operator": "==",
                        "expected": 0,
                    }
                ],
            }
        ]
    )["quality.sta.drv_clean"]
    assert failed["policy"] == "warn"
    assert failed["blocked"] is False
    assert failed["owner"] == "qor"

    missing = items([])["quality.sta.drv_clean"]
    assert missing["policy"] == "warn"
    assert missing["blocked"] is False
    assert missing["state"] != "pass"


def test_harden_mpc_area_gates_use_the_last_pre_route_success_db(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        parameters=Parameters(
            data={
                "mpc": {
                    "core_template": {
                        "minimum_area": 100,
                        "maximum_area": 105,
                    }
                }
            }
        ),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.FLOORPLAN.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.FLOORPLAN.value, "ecc"),
            },
            {
                "name": StepEnum.ROUTING.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.ROUTING.value, "ecc"),
            },
            {
                "name": StepEnum.DRC.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.DRC.value, "ecc"),
            },
        ],
    }
    route_db = tmp_path / "routing_ecc" / "feature" / "routing.db.json"
    route_db.parent.mkdir(parents=True)
    route_db.write_text(
        json.dumps({"Design Layout": {"die_area": 110}}),
        encoding="utf-8",
    )
    drc_db = tmp_path / "drc_ecc" / "feature" / "drc.db.json"
    drc_db.parent.mkdir(parents=True)
    drc_db.write_text(
        json.dumps({"Design Layout": {"die_area": 1}}),
        encoding="utf-8",
    )

    gates = {
        gate["id"]: gate
        for gate in _quality_gates(
            WorkspaceStep(name=StepEnum.HARDEN.value, directory=tmp_path / "harden_ecc"),
            [],
            workspace,
        )
    }

    assert gates["qor.mpc.minimum_area"]["state"] == "pass"
    assert gates["qor.mpc.maximum_area"]["state"] == "failed"
    for gate in gates.values():
        assert gate["metrics"][0]["actual"] == 110
        assert gate["evidence"] == [
            {
                "kind": "feature",
                "path": "routing_ecc/feature/routing.db.json",
                "selector": "/Design Layout/die_area",
            }
        ]


def test_harden_mpc_area_gates_are_omitted_without_a_core_template(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(data={"mpc": {}}),
    )

    assert (
        _quality_gates(
            WorkspaceStep(name=StepEnum.HARDEN.value, directory=tmp_path / "harden_ecc"),
            [],
            workspace,
        )
        == []
    )


def test_harden_mpc_area_gates_are_unavailable_without_a_successful_physical_db(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        parameters=Parameters(
            data={
                "mpc": {
                    "core_template": {
                        "minimum_area": 100,
                        "maximum_area": 200,
                    }
                }
            }
        ),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.DRC.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.DRC.value, "ecc"),
            }
        ],
    }

    gates = _quality_gates(
        WorkspaceStep(name=StepEnum.HARDEN.value, directory=tmp_path / "harden_ecc"),
        [],
        workspace,
    )

    assert [gate["state"] for gate in gates] == ["unavailable", "unavailable"]


def test_harden_checklist_does_not_require_mpc_area_gates_without_mpc(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    summary_path = tmp_path / "harden_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps({"schema_version": 4, "gates": []}),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.HARDEN.value,
        directory=tmp_path / "harden_ecc",
        analysis=EccAnalysis(qor_summary=summary_path),
        checklist=ChecklistState(path=tmp_path / "harden_ecc" / "checklist.json"),
    )

    refresh_step_checklist(workspace, step)

    assert not any(item["id"].startswith("quality.mpc.") for item in step.checklist.checklist)


def test_harden_qor_summary_persists_mpc_area_gate_results(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        parameters=Parameters(
            data={
                "mpc": {
                    "core_template": {
                        "minimum_area": 100,
                        "maximum_area": 105,
                    }
                }
            }
        ),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.ROUTING.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.ROUTING.value, "ecc"),
            }
        ],
    }
    route_db = tmp_path / "routing_ecc" / "feature" / "routing.db.json"
    route_db.parent.mkdir(parents=True)
    route_db.write_text(
        json.dumps({"Design Layout": {"die_area": 110}}),
        encoding="utf-8",
    )

    summary = build_qor_summary_payload(
        workspace,
        WorkspaceStep(name=StepEnum.HARDEN.value, directory=tmp_path / "harden_ecc"),
        StepMetrics(),
    )

    assert summary["quality_status"] == "blocked"
    assert {gate["id"]: gate["state"] for gate in summary["gates"]} == {
        "qor.mpc.minimum_area": "pass",
        "qor.mpc.maximum_area": "failed",
    }


def test_step_checklist_references_v4_qor_gate_without_recomputing_it(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            FlowStepEntry(
                name=step.value,
                tool="ecc",
                state=StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            )
            for step in (
                StepEnum.ROUTING,
                StepEnum.DRC,
                StepEnum.FILLER,
                StepEnum.RCX,
                StepEnum.STA,
                StepEnum.HARDEN,
            )
        ],
    }
    summary_path = tmp_path / "drc_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "gates": [
                    {
                        "id": "qor.drc.clean",
                        "title": "Final DRC clean",
                        "state": "failed",
                        "blocking": True,
                        "metrics": [
                            {"id": "drc_count", "actual": 2, "operator": "==", "expected": 0}
                        ],
                        "evidence": [{"kind": "feature", "path": "feature/drc.step.json"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.DRC.value,
        directory=tmp_path / "drc_ecc",
        analysis=EccAnalysis(qor_summary=summary_path),
        checklist=ChecklistState(path=tmp_path / "drc_ecc" / "checklist.json"),
    )

    assert refresh_step_checklist(workspace, step) is False
    item = step.checklist.checklist[0]
    assert item["id"] == "quality.drc.clean"
    assert item["owner"] == "qor"
    assert item["blocked"] is True
    assert item["source"] == {
        "kind": "qor_gate",
        "path": "drc_ecc/analysis/qor_summary.json",
        "gate_id": "qor.drc.clean",
    }


def test_harden_checklist_blocks_on_failed_mpc_area_gate_and_keeps_route_evidence(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        parameters=Parameters(data={"mpc": {"core_template": {}}}),
    )
    (tmp_path / "home").mkdir()
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            FlowStepEntry(
                name=step.value,
                tool="ecc",
                state=StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            )
            for step in (
                StepEnum.ROUTING,
                StepEnum.DRC,
                StepEnum.FILLER,
                StepEnum.RCX,
                StepEnum.STA,
                StepEnum.HARDEN,
            )
        ],
    }
    summary_path = tmp_path / "harden_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "gates": [
                    {
                        "id": "qor.mpc.minimum_area",
                        "title": "MPC minimum die area",
                        "state": "pass",
                        "metrics": [
                            {
                                "id": "minimum_area",
                                "actual": 110,
                                "operator": ">=",
                                "expected": 100,
                            }
                        ],
                        "evidence": [
                            {"kind": "feature", "path": "routing_ecc/feature/routing.db.json"}
                        ],
                    },
                    {
                        "id": "qor.mpc.maximum_area",
                        "title": "MPC maximum die area",
                        "state": "failed",
                        "metrics": [
                            {
                                "id": "maximum_area",
                                "actual": 110,
                                "operator": "<=",
                                "expected": 105,
                            }
                        ],
                        "evidence": [
                            {"kind": "feature", "path": "routing_ecc/feature/routing.db.json"}
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    step = EccStep(
        name=StepEnum.HARDEN.value,
        directory=tmp_path / "harden_ecc",
        analysis=EccAnalysis(qor_summary=summary_path),
        checklist=ChecklistState(path=tmp_path / "harden_ecc" / "checklist.json"),
    )

    assert refresh_step_checklist(workspace, step) is False
    items = {item["id"]: item for item in step.checklist.checklist}
    assert items["quality.mpc.minimum_area"]["blocked"] is False
    assert items["quality.mpc.maximum_area"]["blocked"] is True
    assert items["quality.mpc.maximum_area"]["evidence"] == [
        {"kind": "feature", "path": "routing_ecc/feature/routing.db.json"}
    ]


def _rtl_item(workspace):
    return next(
        item for item in _workspace_items(workspace) if item["id"] == "provenance.initial.rtl"
    )


def _passing_rtl_item(path):
    return {
        "id": "provenance.initial.rtl",
        "step": "workspace",
        "category": "provenance",
        "owner": "checklist",
        "policy": "block",
        "state": "pass",
        "blocked": False,
        "title": "Initial RTL",
        "summary": "Current output is present and non-empty.",
        "source": {"kind": "provenance", "path": path},
        "evidence": [{"kind": "provenance", "path": path}],
    }


def test_initial_rtl_prefers_configured_filelist_over_verilog_placeholder(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.f").write_text("gcd.sv\n", encoding="utf-8")
    (origin / "gcd.sv").write_text("module gcd; endmodule\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(
            name="gcd",
            # Workspace creation always sets origin_verilog, a placeholder
            # that never exists for filelist inputs.
            origin_verilog=origin / "gcd.v",
            input_filelist=origin / "gcd.f",
        ),
    )

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.f")


def test_initial_rtl_globs_filelist_when_attributes_missing(tmp_path):
    # load_workspace restores neither input_filelist nor .sv sources, so the
    # checklist must rediscover the filelist ahead of any RTL sources.
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.f").write_text("gcd.sv\n", encoding="utf-8")
    (origin / "gcd.sv").write_text("module gcd; endmodule\n", encoding="utf-8")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.f")


def test_initial_rtl_globs_systemverilog_when_attributes_missing(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.sv").write_text("module gcd; endmodule\n", encoding="utf-8")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.sv")


def test_initial_rtl_accepts_plain_verilog(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.v").write_text("module gcd; endmodule\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", origin_verilog=origin / "gcd.v"),
    )

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.v")


def test_initial_rtl_accepts_gzipped_verilog(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "gcd.v.gz").write_bytes(b"\x1f\x8bfake")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))

    assert _rtl_item(workspace) == _passing_rtl_item("origin/gcd.v.gz")


def test_initial_rtl_reports_configured_file_missing(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(
            name="gcd",
            origin_verilog=origin / "gcd.v",
            input_filelist=origin / "gcd.f",
        ),
    )

    assert _rtl_item(workspace) == {
        "id": "provenance.initial.rtl",
        "step": "workspace",
        "category": "provenance",
        "owner": "checklist",
        "policy": "block",
        "state": "failed",
        "blocked": True,
        "title": "Initial RTL",
        "summary": "Required file is missing.",
        "source": {"kind": "provenance", "path": "origin/gcd.f"},
        "evidence": [{"kind": "provenance", "path": "origin/gcd.f"}],
    }


def test_home_checklist_flow_completed_tracks_final_harden_state(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    workspace.flow.path = tmp_path / "home" / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            FlowStepEntry(
                name=step.value,
                tool="ecc",
                state=StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            )
            for step in (
                StepEnum.ROUTING,
                StepEnum.DRC,
                StepEnum.LVS,
                StepEnum.FILLER,
                SkippableStepEnum.POST_ROUTE_LEC,
                StepEnum.RCX,
                StepEnum.STA,
            )
        ]
        + [
            FlowStepEntry(
                name=StepEnum.HARDEN.value,
                tool="ecc",
                state=StateEnum.Ongoing.value,
                **step_fields(StepEnum.HARDEN.value, "ecc"),
            )
        ],
    }
    workspace.flow.data.get("steps", [])[-3]["tool"] = "kepler_formal"
    step = EccStep(
        name=StepEnum.HARDEN.value,
        directory=tmp_path / "harden_ecc",
        checklist=ChecklistState(path=tmp_path / "harden_ecc" / "checklist.json"),
    )

    refresh_step_checklist(workspace, step)
    home_items = {
        item["id"]: item
        for item in json.loads((tmp_path / "home" / "checklist.json").read_text(encoding="utf-8"))[
            "checklist"
        ]
    }
    assert home_items["flow.harden.completed"]["state"] == "failed"
    assert "Ongoing" in home_items["flow.harden.completed"]["summary"]

    workspace.flow.data.get("steps", [])[-1]["state"] = StateEnum.Success.value
    rebuild_home_checklist(workspace)
    home_items = {
        item["id"]: item
        for item in json.loads((tmp_path / "home" / "checklist.json").read_text(encoding="utf-8"))[
            "checklist"
        ]
    }
    assert home_items["flow.harden.completed"]["state"] == "pass"
    assert home_items["flow.harden.completed"]["blocked"] is False
    assert home_items["flow.harden.completed"]["summary"] == (
        "Required flow stage completed successfully."
    )


def test_home_checklist_prefers_step_gate_items_and_backfills_missing_snapshots(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    workspace.flow.path = tmp_path / "home" / "flow.json"
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.DRC.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(StepEnum.DRC.value, "ecc"),
            }
        ],
    }
    summary_path = tmp_path / "drc_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True)
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "analysis_revision": "quality-gates-v4",
                "gates": [
                    {
                        "id": "qor.drc.clean",
                        "title": "Final DRC clean",
                        "state": "failed",
                        "blocking": True,
                        "metrics": [
                            {"id": "drc_count", "actual": 2, "operator": "==", "expected": 0}
                        ],
                        "evidence": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    step_checklist = tmp_path / "drc_ecc" / "checklist.json"
    step_checklist.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "kind": "signoff_checklist",
                "status": "blocked",
                "requirements_status": "present",
                "checklist": [
                    {
                        "id": "quality.drc.clean",
                        "step": StepEnum.DRC.value,
                        "category": "quality_gate",
                        "owner": "qor",
                        "policy": "block",
                        "state": "failed",
                        "blocked": True,
                        "title": "Final DRC clean",
                        "summary": "drc_count=2",
                        "source": {"kind": "qor_gate", "path": "drc_ecc/analysis/qor_summary.json"},
                        "evidence": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with_snapshot = rebuild_home_checklist(workspace)
    assert sum(item["id"] == "quality.drc.clean" for item in with_snapshot["checklist"]) == 1

    step_checklist.unlink()
    backfilled = rebuild_home_checklist(workspace)
    assert sum(item["id"] == "quality.drc.clean" for item in backfilled["checklist"]) == 1


def test_advisory_flow_checks_are_attention_without_blocking(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.ANTENNA_CHECK.value,
                "tool": "ecc",
                "state": StateEnum.Imcomplete.value,
                **step_fields(StepEnum.ANTENNA_CHECK.value, "ecc"),
            },
            {
                "name": StepEnum.EMIR.value,
                "tool": "ecc",
                "state": StateEnum.Unstart.value,
                **step_fields(StepEnum.EMIR.value, "ecc"),
            },
        ],
    }

    items = {item["id"]: item for item in _flow_items(workspace)}

    for item_id in ("flow.antenna_check.completed", "flow.emir.completed"):
        assert items[item_id]["policy"] == "warn"
        assert items[item_id]["state"] == "warning"
        assert items[item_id]["blocked"] is False

    workspace.flow.data.get("steps", [])[0]["state"] = StateEnum.Success.value
    workspace.flow.data.get("steps", [])[1]["state"] = StateEnum.Success.value
    items = {item["id"]: item for item in _flow_items(workspace)}
    assert items["flow.antenna_check.completed"]["state"] == "warning"
    assert items["flow.emir.completed"]["state"] == "warning"


def test_advisory_steps_have_nonblocking_detail_checklists(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": name,
                "tool": "ecc",
                "state": StateEnum.Imcomplete.value,
                **step_fields(name, "ecc"),
            }
            for name in (StepEnum.ANTENNA_CHECK.value, StepEnum.EMIR.value)
        ],
    }
    for name in (StepEnum.ANTENNA_CHECK.value, StepEnum.EMIR.value):
        step = WorkspaceStep(name=name, directory=tmp_path / f"{name}_ecc")
        assert refresh_step_checklist(workspace, step) is True
        items = {item["id"]: item for item in step.checklist.checklist}
        assert items[f"flow.{name.lower()}.completed"]["state"] == "warning"
        assert items[f"flow.{name.lower()}.completed"]["blocked"] is False
        if name == StepEnum.ANTENNA_CHECK.value:
            assert items["artifact.antenna_check.report"]["state"] == "failed"
            assert items["artifact.antenna_check.report"]["blocked"] is False
        else:
            # EMIR additionally reports its data provenance and supply coverage.
            assert len(items) == 3
            assert items["quality.emir.technology"]["state"] == "unavailable"
            assert items["quality.emir.technology"]["blocked"] is False
            assert items["quality.emir.supply_coverage"]["state"] == "unavailable"
            assert items["quality.emir.supply_coverage"]["blocked"] is False


def test_power_and_antenna_reports_are_checklist_artifacts(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    power: Any = EccStep(
        name=StepEnum.POWER_ANALYSIS.value,
        directory=tmp_path / "power_analysis_ecc",
        feature=EccFeature(dir=tmp_path / "power_analysis_ecc" / "feature"),
        report=EccReport(
            dir=tmp_path / "power_analysis_ecc" / "report",
            step=tmp_path / "power_analysis_ecc" / "report" / "power_analysis.rpt",
        ),
    )
    power_step = power.feature.dir / "power_analysis.step.json"
    power_step.parent.mkdir(parents=True)
    power_step.write_text("{}\n", encoding="utf-8")
    power.report.step.parent.mkdir(parents=True)
    power.report.step.write_text("power\n", encoding="utf-8")
    antenna: Any = EccStep(
        name=StepEnum.ANTENNA_CHECK.value,
        directory=tmp_path / "antenna_check_ecc",
        report=EccReport(
            dir=tmp_path / "antenna_check_ecc" / "report",
            step=tmp_path / "antenna_check_ecc" / "report" / "antenna_check.rpt",
        ),
    )
    antenna.report.step.parent.mkdir(parents=True)
    antenna.report.step.write_text("antenna\n", encoding="utf-8")

    items = {
        item["id"]: item
        for item in (
            *_step_artifact_items(workspace, power),
            *_step_artifact_items(workspace, antenna),
        )
    }

    assert items["artifact.power_analysis.report"]["state"] == "pass"
    assert items["artifact.antenna_check.report"]["state"] == "pass"


def test_missing_published_power_report_blocks_checklist(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    power: Any = EccStep(
        name=StepEnum.POWER_ANALYSIS.value,
        directory=tmp_path / "power_analysis_ecc",
        feature=EccFeature(dir=tmp_path / "power_analysis_ecc" / "feature"),
        report=EccReport(
            dir=tmp_path / "power_analysis_ecc" / "report",
            step=tmp_path / "power_analysis_ecc" / "report" / "power_analysis.rpt",
        ),
    )
    power_step = power.feature.dir / "power_analysis.step.json"
    power_step.parent.mkdir(parents=True)
    power_step.write_text("{}\n", encoding="utf-8")

    items = {item["id"]: item for item in _step_artifact_items(workspace, power)}

    assert items["artifact.power_analysis.report"]["state"] == "failed"
    assert items["artifact.power_analysis.report"]["blocked"] is True


def test_legacy_flows_do_not_gain_uncommitted_advisory_checks(tmp_path):
    workspace = Workspace(directory=tmp_path)
    workspace.flow.data = {"schema_version": 3, "steps": []}
    assert not any(item["step"] in ("antenna_check", "emir") for item in _flow_items(workspace))


def test_home_checklist_uses_origin_golden_when_flow_has_no_synthesis(tmp_path):
    origin = tmp_path / "origin" / "gcd.v"
    origin.parent.mkdir()
    origin.write_text("module gcd; imported mapped netlist\nendmodule\n", encoding="utf-8")
    leftover = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v.gz"
    leftover.parent.mkdir(parents=True)
    leftover.write_text("module gcd; leftover synthesis\nendmodule\n", encoding="utf-8")
    gate = tmp_path / "lvs_ecc" / "output" / "gcd_lvs.v.gz"
    gate.parent.mkdir(parents=True)
    gate.write_text("module gcd; lvs\nendmodule\n", encoding="utf-8")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", origin_verilog=origin),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": step.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            }
            for step in (
                StepEnum.FLOORPLAN,
                StepEnum.ROUTING,
                StepEnum.DRC,
                StepEnum.LVS,
                StepEnum.FILLER,
                SkippableStepEnum.POST_ROUTE_LEC,
                StepEnum.RCX,
                StepEnum.STA,
                StepEnum.HARDEN,
            )
        ],
    }
    workspace.flow.data.get("steps", [])[5]["tool"] = "kepler_formal"
    workspace.flow.data.get("steps", [])[5]["input_step"] = "lvs"

    items = {item["id"]: item for item in _flow_items(workspace)}
    assert "flow.post_route_lec.completed" in items
    assert items["flow.post_route_lec.completed"]["state"] == "pass"


def test_home_checklist_ignores_leftover_synthesis_dir_without_synthesis_step(tmp_path):
    leftover = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v.gz"
    leftover.parent.mkdir(parents=True)
    leftover.write_text("module gcd; leftover synthesis\nendmodule\n", encoding="utf-8")
    filler = tmp_path / "filler_ecc" / "output" / "gcd_filler.v.gz"
    filler.parent.mkdir(parents=True)
    filler.write_text("module gcd; filler\nendmodule\n", encoding="utf-8")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": step.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            }
            for step in (
                StepEnum.FLOORPLAN,
                StepEnum.FILLER,
                StepEnum.HARDEN,
            )
        ],
    }

    items = {item["id"]: item for item in _flow_items(workspace)}
    assert leftover.is_file()
    assert "flow.post_route_lec.completed" not in items


def test_home_checklist_uses_current_post_route_lec_result_not_stale_snapshot(tmp_path):
    origin = tmp_path / "origin" / "gcd.v"
    origin.parent.mkdir()
    origin.write_text("module gcd; imported mapped netlist\nendmodule\n", encoding="utf-8")
    gate = tmp_path / "filler_ecc" / "output" / "gcd_filler.v.gz"
    gate.parent.mkdir(parents=True)
    gate.write_text("module gcd; filler\nendmodule\n", encoding="utf-8")
    result_json = (
        tmp_path / "post_route_lec_kepler_formal" / "output" / "gcd_post_route_lec_result.json"
    )
    result_json.parent.mkdir(parents=True)
    origin_digest: Any = file_digest(origin)
    gate_digest: Any = file_digest(gate)
    result_json.write_text(
        json.dumps(
            {
                "status": "proven",
                "golden_verilog": str(origin),
                "gate_verilog": str(gate),
                "golden_sha256": origin_digest[0],
                "gate_sha256": gate_digest[0],
                "golden_size_bytes": origin_digest[1],
                "gate_size_bytes": gate_digest[1],
            }
        ),
        encoding="utf-8",
    )
    stale = tmp_path / "post_route_lec_kepler_formal" / "checklist.json"
    stale.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "kind": "signoff_checklist",
                "checklist": [
                    {
                        "id": "artifact.post_route_lec.result",
                        "step": "post_route_lec",
                        "category": "artifact",
                        "owner": "checklist",
                        "policy": "block",
                        "state": "failed",
                        "blocked": True,
                        "title": "LEC result",
                        "summary": "LEC did not prove equivalence.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "home").mkdir()
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", origin_verilog=origin),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": step.value,
                "tool": "ecc",
                "state": StateEnum.Success.value,
                **step_fields(step.value, "ecc"),
            }
            for step in (
                StepEnum.FILLER,
                StepEnum.LVS,
                SkippableStepEnum.POST_ROUTE_LEC,
                StepEnum.HARDEN,
            )
        ],
    }
    workspace.flow.data.get("steps", [])[2]["tool"] = "kepler_formal"
    workspace.flow.data.get("steps", [])[2]["directory"] = "post_route_lec_kepler_formal"

    home_items = {item["id"]: item for item in rebuild_home_checklist(workspace)["checklist"]}
    assert home_items["artifact.post_route_lec.result"]["state"] == "pass"
    assert home_items["artifact.post_route_lec.result"]["blocked"] is False


@pytest.mark.parametrize("saved_checklist", [True, False], ids=["saved pass", "no step checklist"])
def test_home_checklist_revalidates_an_inserted_lec_proof(tmp_path, saved_checklist):
    from types import SimpleNamespace

    from chipcompiler.tools.lec_result import write_step_result

    rtl = tmp_path / "origin" / "gcd.v"
    rtl.parent.mkdir()
    rtl.write_text("module gcd; endmodule\n", encoding="utf-8")
    fields = step_fields("lec@synthesis", "kepler_formal")
    step_dir = tmp_path / fields["directory"]
    gate = tmp_path / "synthesis_yosys" / "output" / "gcd_synthesis.v"
    gate.parent.mkdir(parents=True)
    gate.write_text("module gcd; endmodule\n", encoding="utf-8")
    result_json = step_dir / "output" / "gcd_lec@synthesis_result.json"
    result_json.parent.mkdir(parents=True)
    write_step_result(
        SimpleNamespace(
            input=SimpleNamespace(golden_verilog=rtl, gate_verilog=gate),
            output=SimpleNamespace(json=result_json),
            report=SimpleNamespace(equiv_status=None, status=None),
        ),
        proven=True,
        golden_kind="rtl",
    )
    # The step checklist saved the pass when the proof was current (or is gone).
    (step_dir / ("checklist.json" if saved_checklist else "unrelated.json")).write_text(
        json.dumps(
            {
                "schema_version": 3,
                "kind": "signoff_checklist",
                "checklist": [
                    {
                        "id": "artifact.lec@synthesis.result",
                        "step": "lec@synthesis",
                        "category": "artifact",
                        "owner": "checklist",
                        "policy": "block",
                        "state": "pass",
                        "blocked": False,
                        "title": "LEC result",
                        "summary": "LEC proved equivalence.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "home").mkdir()
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", origin_verilog=rtl))
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": name,
                "tool": tool,
                "state": StateEnum.Success.value,
                **step_fields(name, tool),
            }
            for name, tool in (("synthesis", "yosys"), ("lec@synthesis", "kepler_formal"))
        ],
    }

    rtl.write_text("module gcd; wire edited; endmodule\n", encoding="utf-8")

    home_items = {item["id"]: item for item in rebuild_home_checklist(workspace)["checklist"]}
    assert (
        home_items["artifact.lec@synthesis.result"]["state"],
        home_items["artifact.lec@synthesis.result"]["blocked"],
    ) == ("failed", True)


def test_rebuild_home_checklist_uses_canonical_workspace_path(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()

    data = rebuild_home_checklist(workspace)

    checklist_file = tmp_path / "home" / "checklist.json"
    assert checklist_file.is_file()
    persisted = json.loads(checklist_file.read_text(encoding="utf-8"))
    assert persisted["checklist"] == data["checklist"]

    Checklist(checklist_file).update(
        step="STA", type="Timing", item="check setup timing", state="pass"
    )
    healed = json.loads(checklist_file.read_text(encoding="utf-8"))
    assert [item["id"] for item in healed["checklist"] if item["step"] == "STA"] == [
        "sta.check.setup.timing"
    ]


def test_home_checklist_omits_post_route_lec_when_ledger_skips_it(tmp_path):
    """A ledger without post_route_lec produces no missing flow item for it."""
    from chipcompiler.data import SkippableStepEnum, StateEnum, StepEnum
    from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist

    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    workspace.flow.path = tmp_path / "home" / "flow.json"
    ledger_without_post_route_lec: list[FlowStepEntry] = [
        FlowStepEntry(
            name=step.value,
            tool="ecc",
            state=StateEnum.Success.value,
            **step_fields(step.value, "ecc"),
        )
        for step in (StepEnum.ROUTING, StepEnum.DRC, StepEnum.LVS, StepEnum.FILLER)
    ] + [
        FlowStepEntry(
            name=StepEnum.RCX.value,
            tool="ecc",
            state=StateEnum.Success.value,
            **step_fields(StepEnum.RCX.value, "ecc"),
        ),
        FlowStepEntry(
            name=StepEnum.STA.value,
            tool="ecc",
            state=StateEnum.Success.value,
            **step_fields(StepEnum.STA.value, "ecc"),
        ),
        FlowStepEntry(
            name=StepEnum.HARDEN.value,
            tool="ecc",
            state=StateEnum.Success.value,
            **step_fields(StepEnum.HARDEN.value, "ecc"),
        ),
    ]
    assert all(
        step["name"] != SkippableStepEnum.POST_ROUTE_LEC.value
        for step in ledger_without_post_route_lec
    )
    workspace.flow.data = {"schema_version": 3, "steps": ledger_without_post_route_lec}

    rebuild_home_checklist(workspace)

    home_items = {
        item["id"]: item
        for item in json.loads((tmp_path / "home" / "checklist.json").read_text(encoding="utf-8"))[
            "checklist"
        ]
    }
    assert "flow.post_route_lec.completed" not in home_items


def test_macro_placement_checklist_blocks_until_manual_locations_are_ready(tmp_path):
    macro_location = tmp_path / "config" / "macro_location.tcl"
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd"),
        parameters=Parameters(data={"macro": {"manual_placement": True}}),
        config={"macro_location": macro_location},
    )
    (tmp_path / "home").mkdir()
    step = EccStep(
        name=StepEnum.MACRO_PLACEMENT.value,
        directory=tmp_path / "macro_placement_ecc",
        checklist=ChecklistState(path=tmp_path / "macro_placement_ecc" / "checklist.json"),
    )

    assert refresh_step_checklist(workspace, step) is False
    item = step.checklist.checklist[0]
    assert item["id"] == "manual.macro.placement.required"
    assert item["blocked"] is True
    assert "Place macros in Chip Viewer" in item["summary"]

    workspace.parameters.data["macro"]["placements"] = [
        {"instance": "u_ram0", "x": 10.0, "y": 20.5, "orientation": "R0"}
    ]
    macro_location.parent.mkdir(parents=True, exist_ok=True)
    macro_location.write_text("placeInstance u_ram0 10 20.5 R0\n", encoding="utf-8")

    assert refresh_step_checklist(workspace, step) is True
    assert step.checklist.checklist[0]["state"] == "pass"


@pytest.mark.parametrize(
    "step_name",
    [
        StepEnum.PRE_FLOORPLAN.value,
        StepEnum.MACRO_PLACEMENT.value,
        StepEnum.PLACEMENT.value,
        StepEnum.CTS.value,
        StepEnum.ROUTING.value,
        StepEnum.FILLER.value,
        SkippableStepEnum.DIFF_OPT.value,
    ],
)
def test_design_building_step_checks_the_design_it_hands_on(tmp_path, step_name):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (tmp_path / "home").mkdir()
    output_dir = tmp_path / step_name / "output"
    output_dir.mkdir(parents=True)
    step = EccStep(
        name=step_name,
        directory=tmp_path / step_name,
        output=EccOutput(
            dir=output_dir,
            def_=output_dir / f"gcd_{step_name}.def.gz",
            verilog=output_dir / f"gcd_{step_name}.v.gz",
            gds=output_dir / f"gcd_{step_name}.gds",
        ),
        checklist=ChecklistState(path=tmp_path / step_name / "checklist.json"),
    )

    # Nothing written yet, as after a failed or cancelled run.
    assert refresh_step_checklist(workspace, step) is False
    expected_ids = [
        (f"artifact.{step_name}.def", "failed"),
        (f"artifact.{step_name}.verilog", "failed"),
    ]
    if step_name == StepEnum.FILLER.value:
        # The filler step also owns antenna repair.
        expected_ids.append(("quality.antenna.repair", "warning"))
    assert [(item["id"], item["state"]) for item in step.checklist.checklist] == expected_ids

    assert step.output.def_ is not None and step.output.verilog is not None
    step.output.def_.write_bytes(b"DEF")
    step.output.verilog.write_bytes(b"module gcd; endmodule")

    # The declared GDS is not required: only filler writes one, and LVS checks it.
    assert refresh_step_checklist(workspace, step) is True
    expected_states = ["pass", "pass"]
    if step_name == StepEnum.FILLER.value:
        expected_states.append("warning")
    assert [item["state"] for item in step.checklist.checklist] == expected_states


@pytest.mark.parametrize(
    "step_name",
    [
        StepEnum.LVS.value,
        StepEnum.DRC.value,
        StepEnum.STA.value,
        StepEnum.DEFVIEW.value,
        "lec@cts",
    ],
)
def test_checker_and_utility_steps_get_no_design_output_items(tmp_path, step_name):
    from chipcompiler.tools.ecc.signoff_checklist import _builds_design

    assert _builds_design(step_name) is False


def test_macro_placement_checklist_has_no_gate_item_without_manual_placement(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))

    assert _step_artifact_items(workspace, EccStep(name=StepEnum.MACRO_PLACEMENT.value)) == []


def _antenna_checklist_item(tmp_path, records):
    from chipcompiler.tools.ecc.signoff_checklist import _quality_gate_items_from_summary

    step_dir = tmp_path / "antennaCheck_ecc"
    step = WorkspaceStep(name=StepEnum.ANTENNA_CHECK.value, directory=step_dir)
    gates = _quality_gates(step, records)
    assert [gate["id"] for gate in gates] == ["qor.antenna.clean"]
    summary = step_dir / "analysis" / "qor_summary.json"
    summary.parent.mkdir(parents=True)
    summary.write_text(json.dumps({"schema_version": 4, "gates": gates}), encoding="utf-8")
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    (item,) = _quality_gate_items_from_summary(
        workspace, step.name, step_dir, summary, ("qor.antenna.clean",)
    )
    return gates[0], item


def test_antenna_violations_block_the_checklist(tmp_path):
    records = [
        _record("antenna_violation_count", 3),
        _record("antenna_signal_net_count", 4213),
        _record("antenna_gate_pin_count", 9781),
    ]
    gate, item = _antenna_checklist_item(tmp_path, records)
    assert gate["state"] == "failed"
    assert item["policy"] == "block"
    assert item["blocked"] is True


def test_antenna_violations_block_even_when_coverage_is_zero(tmp_path):
    records = [
        _record("antenna_violation_count", 2),
        _record("antenna_signal_net_count", 0),
        _record("antenna_gate_pin_count", 0),
    ]
    gate, item = _antenna_checklist_item(tmp_path, records)
    assert gate["state"] == "failed"
    assert item["policy"] == "block"
    assert item["blocked"] is True


def test_clean_analysed_antenna_check_passes_the_checklist(tmp_path):
    records = [
        _record("antenna_violation_count", 0),
        _record("antenna_signal_net_count", 4213),
        _record("antenna_gate_pin_count", 9781),
    ]
    gate, item = _antenna_checklist_item(tmp_path, records)
    assert gate["state"] == "pass"
    assert item["blocked"] is False


@pytest.mark.parametrize(
    "records",
    [
        [
            _record("antenna_violation_count", 0),
            _record("antenna_signal_net_count", 0),
            _record("antenna_gate_pin_count", 9781),
        ],
        [
            _record("antenna_violation_count", 0),
            _record("antenna_signal_net_count", 4213),
            _record("antenna_gate_pin_count", 0),
        ],
        [
            _record("antenna_violation_count", 0),
            _record("antenna_signal_net_count", 4213),
        ],
    ],
)
def test_vacuous_antenna_gate_is_unavailable_and_only_warns(tmp_path, records):
    gate, item = _antenna_checklist_item(tmp_path, records)
    assert gate["state"] == "unavailable"
    assert item["policy"] == "warn"
    assert item["blocked"] is False


def test_timing_optimization_checklist_owns_setup_and_hold_repair(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    step = EccStep(name=SkippableStepEnum.TIMING_OPT.value, tool="sizer")

    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}

    owner = items["quality.timing_opt.repair_owner"]
    assert owner["state"] == "pass"
    assert "rerunning" in owner["summary"]
    hold = items["quality.timing_opt.hold_repair"]
    assert hold["state"] == "warning"
    assert "MIN/FF" in hold["summary"]
    assert hold["policy"] == "warn"
    assert hold["blocked"] is False


def test_timing_optimization_hold_repair_passes_when_min_liberty_is_declared(tmp_path):
    sta_config = tmp_path / "sta_ecc.json"
    sta_config.write_text(json.dumps({"liberty": [{"corner": "MIN", "path": ["ff.lib"]}]}))
    workspace = Workspace(
        directory=tmp_path, design=OriginDesign(name="gcd"), config={"sta": sta_config}
    )
    step = EccStep(name=SkippableStepEnum.TIMING_OPT.value, tool="sizer")

    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}

    assert items["quality.timing_opt.hold_repair"]["state"] == "pass"


@pytest.mark.parametrize(
    ("voltage", "evaluated", "violations", "expected"),
    [
        ("0.95", 1, 0, ("pass", "pass")),
        ("0.94", 10, 2, ("warning", "warning")),
        (None, 0, 0, ("unavailable", "unavailable")),
        (None, None, None, ("unavailable", "unavailable")),
    ],
)
def test_emir_backfill_matches_saved_advisories(tmp_path, voltage, evaluated, violations, expected):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd"))
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {"name": "emir", "tool": "ecc", "state": "Success", **step_fields("emir", "ecc")}
        ],
    }
    step = WorkspaceStep(name="emir", directory=tmp_path / "emir_ecc")
    report = tmp_path / "emir_ecc/report"
    report.mkdir(parents=True)
    if voltage is not None:
        (report / "ir.rpt").write_text(f"{voltage} 1 VDD (0,0) M1\n")
    if evaluated is not None:
        (report / "em_summary.csv").write_text(
            "violations,evaluated,applicable,coverage_percent\n"
            + f"{violations},{evaluated},{evaluated},100\n"
        )
    home = rebuild_home_checklist(workspace, persist=False)
    assert refresh_step_checklist(workspace, step)
    for items in (home["checklist"], step.checklist.checklist):
        by_id = {i["id"]: i for i in items}
        for key, state in zip(("qor.emir.ir_drop", "qor.emir.em_clean"), expected, strict=True):
            item = by_id[key]
            assert (
                item["state"],
                item["owner"],
                item["policy"],
                item["category"],
                item["blocked"],
            ) == (state, "qor", "warn", "quality", False)
