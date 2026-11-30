#!/usr/bin/env python

import json
from typing import Any

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from test.flow_fixture import step_fields


def test_ecc_metrics_extract_harden_artifact_completeness(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.HARDEN.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.output.gds is not None
    step.output.gds.write_text("gds", encoding="utf-8")
    assert step.output.lef is not None
    step.output.lef.write_text("lef", encoding="utf-8")
    assert step.output.lib is not None
    step.output.lib.write_text("lib", encoding="utf-8")
    assert step.output.image is not None
    step.output.image.write_text("png", encoding="utf-8")

    metrics = ecc_metrics.build_metrics_harden(workspace, step)
    assert metrics is not None

    assert metrics.data["harden_gds_exists"] == 1
    assert metrics.data["harden_lef_exists"] == 1
    assert metrics.data["harden_lib_exists"] == 1
    assert "harden_preview_exists" not in metrics.data
    assert "harden_lib_check_exists" not in metrics.data
    assert metrics.data["harden_artifact_missing_count"] == 0
    assert step.analysis.qor_metrics is not None
    records = {
        record["id"]: record
        for record in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["metrics"]
    }
    assert records["harden_artifact_missing_count"]["value"] == 0
    assert records["harden_gds_exists"]["value"] == 1
    assert "harden_preview_exists" not in records
    assert "harden_lib_check_exists" not in records
    assert records["harden_artifact_missing_count"]["source"] == {
        "kind": "feature",
        "path": "feature/harden.step.json",
        "selector": "/harden/artifact_missing_count",
    }
    assert step.feature.step is not None
    harden_feature = json.loads(step.feature.step.read_text(encoding="utf-8"))
    assert harden_feature["harden"]["artifact_missing_count"] == 0
    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["quality_status"] == "pass"
    assert summary["gates"] == []


def _write_harden_signoff_summary(tmp_path, step_name, *, status="pass", hard_gates=None):
    summary_path = tmp_path / f"{step_name}_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "step": step_name,
                "status": status,
                "hard_gates": hard_gates or [],
                "blocking_issues": [],
                "missing_metrics": [],
            }
        ),
        encoding="utf-8",
    )


def _write_harden_signoff_v4_summary(tmp_path, step_name, *, gates):
    summary_path = tmp_path / f"{step_name}_ecc" / "analysis" / "qor_summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "analysis_revision": "quality-gates-v4",
                "analysis_status": "valid",
                "quality_status": (
                    "blocked" if any(gate["state"] == "failed" for gate in gates) else "pass"
                ),
                "gates": gates,
                "missing_metrics": [],
            }
        ),
        encoding="utf-8",
    )


def _write_harden_output_artifacts(step):
    for output_key, contents in (
        ("gds", "gds"),
        ("lef", "lef"),
        ("lib", "lib"),
    ):
        getattr(step.output, output_key).write_text(contents, encoding="utf-8")


def _green_sta_hard_gates():
    return [
        {"id": gate_id, "passed": True}
        for gate_id in (
            "sta_setup_wns_clean",
            "sta_setup_tns_clean",
            "sta_setup_violation_free",
            "sta_hold_wns_clean",
            "sta_hold_tns_clean",
            "sta_hold_violation_free",
        )
    ]


def test_ecc_metrics_harden_summarizes_completed_signoff_sources(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.DRC.value,
                "tool": "ecc",
                "state": "Success",
                **step_fields(StepEnum.DRC.value, "ecc"),
            },
            {
                "name": StepEnum.STA.value,
                "tool": "ecc",
                "state": "Success",
                **step_fields(StepEnum.STA.value, "ecc"),
            },
            {
                "name": StepEnum.RCX.value,
                "tool": "ecc",
                "state": "Success",
                **step_fields(StepEnum.RCX.value, "ecc"),
            },
        ],
    }
    _write_harden_signoff_summary(tmp_path, StepEnum.DRC.value)
    _write_harden_signoff_summary(
        tmp_path,
        StepEnum.STA.value,
        hard_gates=_green_sta_hard_gates(),
    )
    _write_harden_signoff_summary(tmp_path, StepEnum.RCX.value)
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.HARDEN.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    _write_harden_output_artifacts(step)

    ecc_metrics.build_metrics_harden(workspace, step)

    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["schema_version"] == 4
    assert summary["quality_status"] == "pass"
    assert summary["gates"] == []


def test_ecc_metrics_harden_reads_v4_signoff_summary(tmp_path):
    workspace: Any = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.DRC.value,
                "tool": "ecc",
                "state": "Success",
                "category": "CHECKER",
                "directory": "drc_ecc",
            }
        ],
    }
    _write_harden_signoff_v4_summary(
        tmp_path,
        StepEnum.DRC.value,
        gates=[
            {
                "id": "qor.drc.clean",
                "title": "Final DRC clean",
                "state": "failed",
                "blocking": True,
                "metrics": [{"id": "drc_count", "actual": 2, "operator": "==", "expected": 0}],
                "evidence": [],
            }
        ],
    )

    source = ecc_metrics._harden_signoff_source(workspace, StepEnum.DRC.value)

    assert source == {
        "step": StepEnum.DRC.value,
        "flow_completed": True,
        "available": True,
        "status": "blocked",
        "hard_gates": [
            {
                "id": "qor.drc.clean",
                "title": "Final DRC clean",
                "state": "failed",
                "blocking": True,
                "metrics": [{"id": "drc_count", "actual": 2, "operator": "==", "expected": 0}],
                "evidence": [],
            }
        ],
    }
    assert not ecc_metrics._harden_source_passed(source, ("qor.drc.clean",))


def test_ecc_metrics_harden_rejects_stale_signoff_summary(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {
                "name": StepEnum.DRC.value,
                "tool": "ecc",
                "state": "Incomplete",
                **step_fields(StepEnum.DRC.value, "ecc"),
            },
            {
                "name": StepEnum.STA.value,
                "tool": "ecc",
                "state": "Success",
                **step_fields(StepEnum.STA.value, "ecc"),
            },
            {
                "name": StepEnum.RCX.value,
                "tool": "ecc",
                "state": "Success",
                **step_fields(StepEnum.RCX.value, "ecc"),
            },
        ],
    }
    _write_harden_signoff_summary(tmp_path, StepEnum.DRC.value)
    _write_harden_signoff_summary(
        tmp_path,
        StepEnum.STA.value,
        hard_gates=_green_sta_hard_gates(),
    )
    _write_harden_signoff_summary(tmp_path, StepEnum.RCX.value)
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.HARDEN.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    _write_harden_output_artifacts(step)

    ecc_metrics.build_metrics_harden(workspace, step)

    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["schema_version"] == 4
    assert summary["quality_status"] == "pass"
    assert summary["gates"] == []
