import json
from pathlib import Path

import pytest

from chipcompiler.cli.experiments.operations import diagnose_workspace
from test.flow_fixture import step_fields


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_diagnose_workspace_uses_current_flow_and_qor_schema(tmp_path):
    project = tmp_path / "project"
    workspace = project / "ws_0001"
    _write_json(
        workspace / "home" / "flow.json",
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
                    "name": "harden",
                    "tool": "ecc",
                    "state": "Unstart",
                    **step_fields("harden", "ecc"),
                },
            ],
        },
    )
    _write_json(
        workspace / "home" / "checklist.json",
        {
            "status": "blocked",
            "checklist": [
                {
                    "id": "quality.sta.hold_closed",
                    "state": "failed",
                    "blocked": True,
                    "policy": "block",
                }
            ],
        },
    )
    _write_json(
        workspace / "home" / "qor_report.json",
        {"scalar_summary": {"score": 0.0, "status": "FAIL"}},
    )

    assert diagnose_workspace(project, "ws_0001") == {
        "status": "blocked",
        "project": str(project),
        "workspace": str(workspace),
        "flow": {"status": "partial", "failed_steps": [], "failures": []},
        "checklist": {
            "status": "blocked",
            "blocked_count": 1,
            "blocked_items": ["quality.sta.hold_closed"],
        },
        "qor": {"available": True, "score": 0.0},
        "missing_artifacts": [],
        "next_actions": [
            f"ecc report checklist --project {project} --workspace ws_0001",
            f"ecc run --project {project} --workspace ws_0001 --resume",
        ],
    }


def test_diagnose_workspace_reports_non_advisory_failed_step(tmp_path):
    project = tmp_path / "project"
    workspace = project / "ws_0001"
    _write_json(
        workspace / "home" / "flow.json",
        {
            "schema_version": 3,
            "steps": [
                {
                    "name": "synthesis",
                    "tool": "yosys",
                    "state": "Incomplete",
                    **step_fields("synthesis", "yosys"),
                },
                {
                    "name": "harden",
                    "tool": "ecc",
                    "state": "Unstart",
                    **step_fields("harden", "ecc"),
                },
            ],
        },
    )
    _write_json(workspace / "home" / "checklist.json", {"status": "ready", "checklist": []})
    _write_json(
        workspace / "home" / "qor_report.json",
        {"scalar_summary": {"score": 12.5, "status": "RED"}},
    )

    result = diagnose_workspace(project, "ws_0001")

    assert result["status"] == "failed"
    assert result["flow"] == {"status": "failed", "failed_steps": ["synthesis"], "failures": []}
    assert result["next_actions"] == [
        f"ecc log synthesis --project {project} --workspace ws_0001",
        f"ecc run --project {project} --workspace ws_0001 --resume",
    ]
    assert result["qor"] == {"available": True, "score": 12.5}


def test_diagnose_workspace_does_not_fail_on_advisory_step(tmp_path):
    project = tmp_path / "project"
    workspace = project / "ws_0001"
    _write_json(
        workspace / "home" / "flow.json",
        {
            "schema_version": 3,
            "steps": [
                {
                    "name": "antenna_check",
                    "tool": "ecc",
                    "state": "Incomplete",
                    **step_fields("antenna_check", "ecc"),
                },
                {
                    "name": "emir",
                    "tool": "ecc",
                    "state": "Success",
                    **step_fields("emir", "ecc"),
                },
                {
                    "name": "harden",
                    "tool": "ecc",
                    "state": "Unstart",
                    **step_fields("harden", "ecc"),
                },
            ],
        },
    )
    _write_json(workspace / "home" / "checklist.json", {"status": "ready", "checklist": []})
    _write_json(
        workspace / "home" / "qor_report.json",
        {"scalar_summary": {"score": 50.0, "status": "RED"}},
    )

    result = diagnose_workspace(project, "ws_0001")

    assert result["status"] == "attention"
    assert result["flow"] == {"status": "partial", "failed_steps": [], "failures": []}


@pytest.mark.parametrize(("kind", "reads_the_log"), [("tool_error", True), ("cancelled", False)])
def test_diagnose_workspace_reports_why_a_step_failed(tmp_path, kind, reads_the_log):
    project = tmp_path / "project"
    workspace = project / "ws_0001"
    failure = {
        "kind": kind,
        "summary": "ERROR: Module `top' not found!",
        "message": "synthesis(yosys) worker reported failure",
        "log": "01_synthesis_yosys/log/synthesis.log",
        "evidence": [{"line": 78, "level": "error", "text": "ERROR: Module `top' not found!"}],
    }
    _write_json(
        workspace / "home" / "flow.json",
        {
            "schema_version": 3,
            "steps": [
                {
                    "name": "synthesis",
                    "tool": "yosys",
                    "state": "Incomplete",
                    "failure": failure,
                    **step_fields("synthesis", "yosys"),
                }
            ],
        },
    )

    result = diagnose_workspace(project, "ws_0001")

    assert result["flow"]["failures"] == [
        {
            "step": "synthesis",
            "failure_kind": kind,
            "reason": "ERROR: Module `top' not found!",
            "reason_log": "01_synthesis_yosys/log/synthesis.log:78",
        }
    ]
    selector = f"--project {project} --workspace ws_0001"
    assert result["next_actions"] == [
        *([f"ecc log synthesis {selector}"] if reads_the_log else []),
        f"ecc run {selector} --resume",
    ]
