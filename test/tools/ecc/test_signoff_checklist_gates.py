import json
from typing import Any

import pytest

from chipcompiler.data import (
    EccFeature,
    EccReport,
    EccStep,
    OriginDesign,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    Workspace,
    WorkspaceStep,
)
from chipcompiler.tools.ecc.metrics import _quality_gates
from chipcompiler.tools.ecc.signoff_checklist import (
    _flow_items,
    _lec_artifact_items,
    _step_artifact_items,
    rebuild_home_checklist,
    refresh_step_checklist,
)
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
