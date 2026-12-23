import json
import os
from types import SimpleNamespace

import pytest

from chipcompiler.analysis.qor.report import build_qor_report, generate_qor_report
from chipcompiler.engine.signoff.report_checklist import (
    build_checklist_report,
    generate_checklist_report,
)
from test.analysis.qor.helpers import touch_qor_evidence
from test.flow_fixture import step_fields


def _write(path, payload):
    if str(path).endswith("qor_metrics.json"):
        touch_qor_evidence(path, payload)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(payload, f)


def _metric(metric_id, value, project_role="final", **overrides):
    record = {
        "id": metric_id,
        "display_name": metric_id,
        "value": value,
        "unit": "",
        "category": "timing",
        "direction": "lower_is_better",
        "scope": "project",
        "corner": None,
        "project_role": project_role,
        "step_role": "primary",
        "rating": {"gate": False, "score": True, "trend": True},
        "source": {"kind": "analysis", "path": "feature/x.json"},
    }
    record.update(overrides)
    return record


def _metrics_payload(metrics):
    return {
        "schema_version": 3,
        "kind": "qor_metrics",
        "metrics": metrics,
    }


def _make_workspace(tmp_path, *, with_metrics=True, with_checklist=True):
    root = tmp_path / "ws"
    _write(
        root / "home" / "flow.json",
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
                    "name": "floorplan",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("floorplan", "ecc"),
                },
                {
                    "name": "placement",
                    "tool": "dreamplace",
                    "state": "Success",
                    **step_fields("placement", "dreamplace"),
                },
                {
                    "name": "cts",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("cts", "ecc"),
                },
                {
                    "name": "routing",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("routing", "ecc"),
                },
                {
                    "name": "drc",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("drc", "ecc"),
                },
                {
                    "name": "lvs",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("lvs", "ecc"),
                },
                {
                    "name": "rcx",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("rcx", "ecc"),
                },
                {
                    "name": "sta",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("sta", "ecc"),
                },
                {
                    "name": "harden",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("harden", "ecc"),
                },
            ],
        },
    )
    from chipcompiler.data.workspace.config import save_workspace_config

    assert save_workspace_config(root, {"design": "gcd", "frequency_max": 50.0})
    if with_metrics:
        _write(
            root / "drc_ecc" / "analysis" / "qor_metrics.json",
            _metrics_payload([_metric("drc_count", 0, "gate")]),
        )
        _write(
            root / "lvs_ecc" / "analysis" / "qor_metrics.json",
            _metrics_payload([_metric("lvs_count", 0, "gate")]),
        )
        _write(
            root / "rcx_ecc" / "analysis" / "qor_metrics.json",
            _metrics_payload(
                [
                    _metric("rcx_spef_file_count", 1, "gate"),
                    _metric("rcx_expected_corner_count", 1, "trend"),
                    _metric("rcx_missing_corner_count", 0, "gate"),
                ]
            ),
        )
        _write(
            root / "sta_ecc" / "analysis" / "qor_metrics.json",
            _metrics_payload(
                [
                    _metric("sta_setup_wns", 0.05, "gate", unit="ns"),
                    _metric("sta_setup_tns", 0.0, "gate", unit="ns"),
                    _metric("sta_hold_wns", 0.02, "gate", unit="ns"),
                    _metric("sta_hold_tns", 0.0, "gate", unit="ns"),
                    _metric("sta_setup_violation_count", 0, "gate"),
                    _metric("sta_hold_violation_count", 0, "gate"),
                    _metric("sta_max_transition_violation_count", 0, "gate"),
                    _metric("sta_max_capacitance_violation_count", 0, "gate"),
                    _metric("sta_max_fanout_violation_count", 0, "gate"),
                    _metric("sta_expected_corner_count", 1, "trend"),
                    _metric("sta_missing_corner_count", 0, "gate"),
                ]
            ),
        )
        _write(
            root / "harden_ecc" / "analysis" / "qor_metrics.json",
            _metrics_payload([_metric("harden_artifact_missing_count", 0, "final")]),
        )
    if with_checklist:
        _write(
            root / "home" / "checklist.json",
            {
                "schema_version": 3,
                "kind": "signoff_checklist",
                "checker_revision": "signoff-v1",
                "generated_at": "2026-01-01T00:00:00Z",
                "status": "attention",
                "summary": {"passed": 2, "blocked": 1, "attention": 1, "unavailable": 0},
                "checklist": [
                    {
                        "id": "flow.route",
                        "step": "routing",
                        "category": "flow",
                        "title": "Routing complete",
                        "owner": "checklist",
                        "policy": "block",
                        "state": "pass",
                        "blocked": False,
                        "summary": "ok",
                        "source": {},
                        "evidence": [],
                    },
                    {
                        "id": "quality.drc.clean",
                        "step": "drc",
                        "category": "quality",
                        "title": "DRC clean",
                        "owner": "checklist",
                        "policy": "block",
                        "state": "failed",
                        "blocked": True,
                        "summary": "drc_count=2 (required == 0)",
                        "source": {},
                        "evidence": [
                            {"kind": "feature", "path": "drc_ecc/analysis/qor_summary.json"}
                        ],
                    },
                    {
                        "id": "harden.gds",
                        "step": "harden",
                        "category": "artifact",
                        "title": "Harden GDS",
                        "owner": "checklist",
                        "policy": "warn",
                        "state": "warning",
                        "blocked": False,
                        "summary": "optional file missing",
                        "source": {},
                        "evidence": [],
                    },
                    {
                        "id": "sta.corner",
                        "step": "sta",
                        "category": "quality",
                        "title": "Corner coverage",
                        "owner": "checklist",
                        "policy": "block",
                        "state": "pass",
                        "blocked": False,
                        "summary": "",
                        "source": {},
                        "evidence": [],
                    },
                ],
            },
        )

    class _Flow:
        def __init__(self, data):
            self.data = data

    with open(root / "home" / "flow.json") as f:
        flow_data = json.load(f)

    return SimpleNamespace(
        directory=str(root),
        name="gcd",
        design=SimpleNamespace(name="gcd"),
        flow=_Flow(flow_data),
    )


class TestBuildQorReport:
    def test_clean_workspace_rates_continuous_quality(self, tmp_path):
        # This fixture carries signoff-passing metrics only: timing is the
        # sole evaluated quality coordinate. WS=+0.05ns of a 20ns clock
        # falls below the 1ns guardband and hold=+0.02ns is below the 0.03ns
        # guardband, so the blended QT = 59.833 and the projection is RED —
        # honest, since no area/interconnect/robustness evidence exists and
        # weights renormalize over {timing} alone.
        report = build_qor_report(_make_workspace(tmp_path))
        assert report.feasibility.status == "PASS"
        by_key = {dim.key: dim for dim in report.dimension_scores}
        expected_qt = 0.75 * 52.0 + 0.25 * (50.0 + 50.0 * (0.02 / 0.03))
        assert by_key["timing"].value == pytest.approx(expected_qt)
        assert by_key["timing"].state == "FAIL"
        assert report.overall_score == pytest.approx(expected_qt)
        assert report.scalar_summary.status == "RED"
        # Only timing is evaluated (weight 0.30): the band is provisional.
        assert report.scalar_summary.coverage == pytest.approx(0.30)
        assert report.scalar_summary.band_provisional is True
        text = generate_qor_report(_make_workspace(tmp_path))
        assert "Status: RED (provisional)" in text
        assert "Coverage: 30.0%" in text

    def test_dimension_scores_carry_the_five_coordinates(self, tmp_path):
        report = build_qor_report(_make_workspace(tmp_path))
        assert {dim.key for dim in report.dimension_scores} == {
            "timing",
            "interconnect",
            "area",
            "power",
            "robustness",
        }
        # No placed area or power budget in this fixture: they stay UNKNOWN.
        by_key = {dim.key: dim for dim in report.dimension_scores}
        assert by_key["power"].value is None
        assert by_key["power"].state == "UNKNOWN"

    def test_stale_metrics_of_unstarted_steps_do_not_score(self, tmp_path):
        workspace = _make_workspace(tmp_path)
        for step in workspace.flow.data["steps"]:
            if step["name"] == "drc":
                step["state"] = "Unstart"

        report = build_qor_report(workspace)

        assert report.feasibility.status == "NOT_VERIFIED"
        drc_gate = next(g for g in report.feasibility.gates if g.id == "GATE_DRC")
        assert drc_gate.state == "unavailable"
        assert drc_gate.availability == "not_verified"

    def test_signoff_failure_vetoes_the_score(self, tmp_path):
        workspace = _make_workspace(tmp_path)
        _write(
            os.path.join(workspace.directory, "drc_ecc", "analysis", "qor_metrics.json"),
            _metrics_payload([_metric("drc_count", 2, "gate")]),
        )
        report = build_qor_report(workspace)
        assert report.feasibility.status == "PHYSICAL_FAIL"
        assert report.overall_score == 0.0
        assert report.scalar_summary.status == "FAIL"

    def test_empty_workspace_report(self, tmp_path):
        # Steps completed per the ledger but no payloads survived: that is
        # corrupt/missing evidence (UNKNOWN), not an omitted verification.
        report = build_qor_report(_make_workspace(tmp_path, with_metrics=False))
        assert report.overall_score is None
        assert report.scalar_summary.status == "NOT_RATED"
        assert report.feasibility.status == "UNKNOWN"
        text = generate_qor_report(_make_workspace(tmp_path, with_metrics=False))
        assert "NOT_RATED" in text
        assert "UNKNOWN" in text

    def test_missing_evidence_of_completed_stage_is_unknown(self, tmp_path):
        workspace = _make_workspace(tmp_path)
        _write(
            os.path.join(workspace.directory, "lvs_ecc", "analysis", "qor_metrics.json"),
            {"broken": True},
        )
        report = build_qor_report(workspace)
        assert report.feasibility.status == "UNKNOWN"
        lvs_gate = next(g for g in report.feasibility.gates if g.id == "GATE_LVS")
        assert lvs_gate.availability == "corrupt"

    def test_uses_loaded_workspace_parameters(self, tmp_path):
        workspace = _make_workspace(tmp_path)
        workspace.name = ""
        workspace.design = SimpleNamespace(name="")
        workspace.parameters = SimpleNamespace(data={"design": "from_params"})

        assert build_qor_report(workspace).design == "from_params"

    def test_text_report_layout(self, tmp_path):
        text = generate_qor_report(_make_workspace(tmp_path))
        assert "ECC QoR ANALYSIS REPORT" in text
        assert "FEASIBILITY STATUS" in text
        assert "EVIDENCE STATE" in text
        assert "QoR COMPOSITE" in text
        assert "[PHYSICAL QoR RECORD BREAKDOWN]" in text
        assert "[PRIORITIZED INTERVENTION HYPOTHESES]" in text
        assert "(No active feasibility blockers detected)" in text


class TestWriteQorReportSnapshot:
    def test_prebuilt_snapshot_is_persisted_to_home_json(self, tmp_path):
        from chipcompiler.analysis.qor import report_path, write_qor_report

        workspace = _make_workspace(tmp_path)
        report = build_qor_report(workspace)

        destination = write_qor_report(workspace, report)

        assert destination == report_path(workspace)
        saved = json.loads(destination.read_text())
        assert saved["timestamp"] == report.timestamp
        assert saved["scoring_engine"] == report.scoring_engine


class TestChecklistReport:
    def test_build_from_checklist_json(self, tmp_path):
        report = build_checklist_report(_make_workspace(tmp_path))
        assert report.available is True
        assert report.status == "attention"
        assert len(report.items) == 4
        assert len(report.blocked_items) == 1
        assert report.blocked_items[0].id == "quality.drc.clean"
        assert len(report.attention_items) == 1

    def test_unavailable_when_missing(self, tmp_path):
        report = build_checklist_report(_make_workspace(tmp_path, with_checklist=False))
        assert report.available is False

    def test_text_report(self, tmp_path):
        text = generate_checklist_report(_make_workspace(tmp_path))
        assert "ECC SIGNOFF CHECKLIST REPORT" in text
        assert "ATTENTION" in text
        assert "quality.drc.clean" not in text  # table shows titles, not ids
        assert "DRC clean" in text
        assert "evidence: drc_ecc/analysis/qor_summary.json" in text
        assert "END OF CHECKLIST REPORT" in text

    def test_unavailable_text(self, tmp_path):
        text = generate_checklist_report(_make_workspace(tmp_path, with_checklist=False))
        assert "Checklist unavailable" in text


class TestGateEvidence:
    def test_deleted_gate_evidence_makes_gate_unknown(self, tmp_path):
        workspace = _make_workspace(tmp_path)
        assert build_qor_report(workspace).feasibility.status != "UNKNOWN"
        os.remove(os.path.join(workspace.directory, "lvs_ecc", "feature", "x.json"))
        report = build_qor_report(workspace)
        gate = next(g for g in report.feasibility.gates if g.id == "GATE_LVS")
        assert gate.state == "unavailable"
        assert report.feasibility.status == "UNKNOWN"
