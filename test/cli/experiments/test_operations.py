import json

import pytest

from chipcompiler.cli.experiments import operations
from test.flow_fixture import step_fields


def _workspace(tmp_path, flow):
    workspace = tmp_path / "default"
    (workspace / "home").mkdir(parents=True)
    (workspace / "home" / "flow.json").write_text(json.dumps(flow), encoding="utf-8")
    return workspace


@pytest.mark.parametrize(
    "summary,exit_code,expected",
    [
        ({"status": "running", "run_state": "running"}, 0, "unknown"),
        ({"status": "orphaned"}, 0, "unknown"),
        ({"status": "missing"}, 0, "unknown"),
        ({"status": "corrupt"}, 0, "unknown"),
        ({"status": "success", "run_state": "running_remote"}, 0, "unknown"),
        ({"status": "success", "run_state": "idle"}, 0, "unknown"),
        ({"status": "running"}, 1, "failed"),
    ],
)
def test_empty_step_list_is_not_evidence_of_success(
    tmp_path, monkeypatch, summary, exit_code, expected
):
    workspace = _workspace(tmp_path, {"schema_version": 3, "steps": []})
    monkeypatch.setattr(operations, "_json_command", lambda *_args: (0, [summary]))
    assert (
        operations.collect_candidate_evidence(tmp_path, workspace, exit_code)["status"] == expected
    )


@pytest.mark.parametrize("summary", [{"status": "orphaned"}, {"run_state": "running_remote"}])
def test_previous_success_does_not_rate_an_unsettled_run(tmp_path, monkeypatch, summary):
    workspace = _workspace(tmp_path, {"steps": [{"name": "sta", "state": "Success"}]})
    monkeypatch.setattr(operations, "_json_command", lambda *_args: (0, [summary]))
    assert operations.collect_candidate_evidence(tmp_path, workspace, 0)["status"] == "unknown"


def test_collect_candidate_evidence_reads_a_blocked_flow_projection(tmp_path, monkeypatch):
    workspace = _workspace(
        tmp_path,
        {
            "schema_version": 3,
            "steps": [
                {
                    "name": "sta",
                    "tool": "ecc",
                    "state": "Success",
                    "checklist_status": {"status": "blocked", "blocked": True},
                    **step_fields("sta", "ecc"),
                }
            ],
        },
    )
    monkeypatch.setattr(operations, "_json_command", lambda *_args: (0, []))

    evidence = operations.collect_candidate_evidence(tmp_path, workspace, 0)

    assert evidence["status"] == "blocked"
    assert evidence["step_statuses"] == [
        {"name": "sta", "status": "success", "checklist": "blocked"}
    ]


def test_collect_candidate_evidence_does_not_block_passed_flow_steps(tmp_path, monkeypatch):
    workspace = _workspace(
        tmp_path,
        {
            "schema_version": 3,
            "steps": [
                {
                    "name": "sta",
                    "tool": "ecc",
                    "state": "Success",
                    "checklist_status": {"status": "passed", "blocked": False},
                    **step_fields("sta", "ecc"),
                }
            ],
        },
    )
    monkeypatch.setattr(operations, "_json_command", lambda *_args: (0, []))

    evidence = operations.collect_candidate_evidence(tmp_path, workspace, 0)

    assert evidence["status"] == "passed"
    assert evidence["step_statuses"] == [
        {"name": "sta", "status": "success", "checklist": "passed"}
    ]


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (
            {"step": "sta", "status": "success", "checklist_status": "blocked"},
            "blocked",
        ),
        (
            {
                "step": "sta",
                "status": "success",
                "checklist_status": "unknown",
                "checklist_blocked": True,
            },
            "blocked",
        ),
        (
            {
                "step": "sta",
                "status": "success",
                "checklist_status": "passed",
                "checklist_blocked": False,
            },
            "passed",
        ),
    ],
)
def test_collect_candidate_evidence_reads_status_step_records(
    tmp_path, monkeypatch, record, expected
):
    workspace = _workspace(tmp_path, {"schema_version": 3, "steps": []})
    payload = [
        {"workspace_id": "default", "status": "success", "workspace": str(workspace)},
        record,
    ]

    def json_command(_project, _workspace, command):
        return (0, payload if command == "status" else [])

    monkeypatch.setattr(operations, "_json_command", json_command)

    evidence = operations.collect_candidate_evidence(tmp_path, workspace, 0)

    assert evidence["status"] == expected
    assert evidence["step_statuses"][0]["checklist"] == expected


def test_collect_candidate_evidence_keeps_incomplete_steps_out_of_passed(tmp_path, monkeypatch):
    workspace = _workspace(
        tmp_path,
        {
            "schema_version": 3,
            "steps": [
                {
                    "name": "sta",
                    "tool": "ecc",
                    "state": "Incomplete",
                    **step_fields("sta", "ecc"),
                }
            ],
        },
    )
    monkeypatch.setattr(operations, "_json_command", lambda *_args: (0, []))

    evidence = operations.collect_candidate_evidence(tmp_path, workspace, 0)

    assert evidence["status"] == "unknown"
    assert evidence["step_statuses"] == [
        {"name": "sta", "status": "incomplete", "checklist": "unknown"}
    ]


def test_summarize_evidence_reads_current_v3_flow_checklist_and_qor_schemas():
    summary = operations.summarize_evidence(
        flow={"schema_version": 3, "steps": [{"name": "synthesis", "state": "Success"}]},
        checklist={
            "schema_version": 3,
            "kind": "signoff_checklist",
            "status": "attention",
            "checklist": [
                {"id": "a", "state": "pass", "policy": "block"},
                {"id": "b", "state": "warning", "policy": "warn"},
            ],
        },
        qor={"schema_version": 3, "scalar_summary": {"status": "RATED", "score": 88.5}},
        payloads={"drc": {"violation_count": 2}},
    )

    assert summary == {
        "flow_status": "success",
        "checklist_status": "attention",
        "qor": 88.5,
        "violation_count": 2,
    }
