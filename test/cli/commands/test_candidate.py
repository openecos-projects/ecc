"""CLI tests for `ecc candidate` optimization candidate commands."""

import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import chipcompiler
from chipcompiler.cli import main as cli_main
from chipcompiler.cli.candidate.delivery import _relocate_candidate_path, _rewrite_candidate_text


def _parse_last_record(stdout: str) -> dict[str, Any]:
    lines = [line for line in stdout.splitlines() if line.strip()]
    assert lines, f"Expected JSON output, got empty stdout: {stdout!r}"
    record = json.loads(lines[-1])
    assert isinstance(record, dict)
    return record


def _create_workspace(project: Path, name: str = "ws_base") -> Path:
    rc = cli_main.run(
        [
            "workspace",
            "create",
            name,
            "--from",
            "synthesis",
            "--to",
            "synthesis",
            "--project",
            str(project),
            "--plain",
        ]
    )
    assert rc == 0
    return project / name


def _write_operation_ledger(
    workspace_dir: Path,
    workspace_id: str,
    candidate_id: str,
    operation_id: str,
    *,
    state: str = "succeeded",
) -> Path:
    operations_dir = workspace_dir / ".agent" / "operations"
    operations_dir.mkdir(parents=True, exist_ok=True)
    op_workspace = f"{workspace_id}::candidate::{candidate_id}"
    ledger = operations_dir / f"{candidate_id}.json"
    ledger.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "workspaceId": op_workspace,
                "operations": [
                    {
                        "operationId": operation_id,
                        "runSessionId": "session-1",
                        "kind": "candidate_rerun",
                        "origin": "gui",
                        "workspaceId": op_workspace,
                        "idempotencyKey": f"key-{candidate_id}",
                        "commandFingerprint": "fp-1",
                        "sequence": 1,
                        "state": state,
                        "cancelRequested": False,
                        "createdAt": 1000.0,
                        "updatedAt": 1001.0,
                        "result": None,
                        "error": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return ledger


def test_candidate_version_reports_ecc_version(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main.run(["candidate", "version"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"eccVersion": chipcompiler.__version__}


def test_candidate_rejects_relative_project_path(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main.run(["candidate", "capabilities", "--project", "relative/proj", "--", "ws_1"])
    assert rc == 1
    record = _parse_last_record(capsys.readouterr().out)
    assert record["record"] == "candidate_error"
    assert record["code"] == "candidate_error"
    assert "absolute Project path" in record["message"]


def test_candidate_capabilities_accepts_studio_arg_order(
    fresh_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _create_workspace(fresh_project, "ws_base")
    capsys.readouterr()

    rc = cli_main.run(
        ["candidate", "capabilities", "--project", str(fresh_project), "--", "ws_base"]
    )
    assert rc == 0
    record = _parse_last_record(capsys.readouterr().out)
    assert record["record"] == "candidate_capabilities"
    assert record["eccVersion"] == chipcompiler.__version__
    assert isinstance(record["schema"], str)
    assert isinstance(record["schema_version"], int)
    assert isinstance(record["targets"], list)


def test_candidate_status_and_operation_cancel(
    fresh_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_dir = _create_workspace(fresh_project, "ws_base")
    candidate_id = "candidate-0123456789abcdef-r01"
    op_id = "operation-0123456789abcdef0123456789abcdef"
    _write_operation_ledger(ws_dir, "ws_base", candidate_id, op_id, state="succeeded")
    capsys.readouterr()

    rc = cli_main.run(
        [
            "candidate",
            "status",
            "--candidate",
            candidate_id,
            "--project",
            str(fresh_project),
            "--",
            "ws_base",
        ]
    )
    assert rc == 0
    status_record = _parse_last_record(capsys.readouterr().out)
    assert status_record["record"] == "candidate_status"
    assert status_record["workspaceId"] == f"ws_base::candidate::{candidate_id}"
    assert status_record["operations"][0]["operationId"] == op_id

    # Terminal operation does not accept cancel.
    rc = cli_main.run(
        [
            "candidate",
            "operation",
            "--id",
            op_id,
            "--cancel",
            "--project",
            str(fresh_project),
            "--",
            "ws_base",
        ]
    )
    assert rc == 0
    op_record = _parse_last_record(capsys.readouterr().out)
    assert op_record["record"] == "candidate_operation"
    assert op_record["accepted"] is False
    assert op_record["operation"]["operationId"] == op_id
    assert not (ws_dir / ".agent" / "operations" / f"{op_id}.cancel").exists()


def test_candidate_status_missing_candidate_emits_error(
    fresh_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _create_workspace(fresh_project, "ws_base")
    capsys.readouterr()

    rc = cli_main.run(
        [
            "candidate",
            "status",
            "--candidate",
            "candidate-0123456789abcdef-missing",
            "--project",
            str(fresh_project),
            "--",
            "ws_base",
        ]
    )
    assert rc == 1
    record = _parse_last_record(capsys.readouterr().out)
    assert record["record"] == "candidate_error"
    assert record["code"] == "candidate_unavailable"


def test_candidate_cleanup_removes_matching_episode_directories(
    fresh_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_dir = _create_workspace(fresh_project, "ws_base")
    prefix = "candidate-0123456789abcdef-"
    keep_dir = ws_dir / ".agent" / "candidates" / "candidate-fedcba9876543210-r01"
    drop_dir = ws_dir / ".agent" / "candidates" / f"{prefix}r01"
    keep_dir.mkdir(parents=True)
    drop_dir.mkdir(parents=True)
    capsys.readouterr()

    rc = cli_main.run(
        [
            "candidate",
            "cleanup",
            "--prefix",
            prefix,
            "--project",
            str(fresh_project),
            "--",
            "ws_base",
        ]
    )
    assert rc == 0
    record = _parse_last_record(capsys.readouterr().out)
    assert record == {"record": "candidate_cleanup", "removed": 1}
    assert not drop_dir.exists()
    assert keep_dir.exists()

    rc = cli_main.run(
        [
            "candidate",
            "cleanup",
            "--prefix",
            "bad-prefix",
            "--project",
            str(fresh_project),
            "--",
            "ws_base",
        ]
    )
    assert rc == 1
    err = _parse_last_record(capsys.readouterr().out)
    assert err["record"] == "candidate_error"


def test_candidate_retain_validates_digest_and_target(
    fresh_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _create_workspace(fresh_project, "ws_base")
    capsys.readouterr()

    rc = cli_main.run(
        [
            "candidate",
            "retain",
            "--candidate",
            "candidate-0123456789abcdef-r01",
            "--manifest-sha256",
            "not-a-sha256",
            "--target",
            "ws_saved",
            "--project",
            str(fresh_project),
            "--",
            "ws_base",
        ]
    )
    assert rc == 1
    record = _parse_last_record(capsys.readouterr().out)
    assert record["record"] == "candidate_error"
    assert "SHA-256" in record["message"]


@pytest.mark.parametrize(
    ("raw_bytes", "expected_snippet"),
    [
        (b"{" + b" " * 65_537 + b"}", "exceeds 64 KiB"),
        (json.dumps({"workspace_id": "ws_base"}).encode("utf-8"), "Invalid candidate request"),
        (json.dumps({"unknown_field": 1}).encode("utf-8"), "Unknown candidate request fields"),
    ],
)
def test_candidate_rerun_rejects_invalid_stdin_requests(
    fresh_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_bytes: bytes,
    expected_snippet: str,
) -> None:
    _create_workspace(fresh_project, "ws_base")
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(raw_bytes)))

    rc = cli_main.run(["candidate", "rerun", "--project", str(fresh_project), "--", "ws_base"])
    assert rc == 1
    record = _parse_last_record(capsys.readouterr().out)
    assert record["record"] == "candidate_error"
    assert expected_snippet in record["message"]


def test_relocate_candidate_paths_and_text(tmp_path: Path) -> None:
    parent = tmp_path / "ws_parent"
    candidate = parent / ".agent" / "candidates" / "cand_2"
    sibling = parent / ".agent" / "candidates" / "cand_1"
    staging = tmp_path / "ws_staging"
    dest = tmp_path / "ws_retained"

    assert _relocate_candidate_path(str(candidate / "a/b.def"), candidate, parent, dest) == str(
        dest / "a/b.def"
    )
    assert _relocate_candidate_path(str(sibling / "a/b.def"), candidate, parent, dest) == str(
        dest / "a/b.def"
    )
    assert _relocate_candidate_path(str(parent / "rtl/top.v"), candidate, parent, dest) == str(
        dest / "rtl/top.v"
    )
    assert _relocate_candidate_path("/opt/pdk/tech.lef", candidate, parent, dest) == (
        "/opt/pdk/tech.lef"
    )
    assert _relocate_candidate_path("relative/path.v", candidate, parent, dest) == "relative/path.v"

    tcl = f'read_def "{candidate}/step/out.def"\nsource "{sibling}/init.tcl"\nset p "{staging}"\n'
    rewritten = _rewrite_candidate_text(tcl, candidate, parent, staging, dest)
    assert str(candidate) not in rewritten
    assert str(sibling) not in rewritten
    assert str(staging) not in rewritten
    assert f'"{dest}/step/out.def"' in rewritten
    assert f'"{dest}/init.tcl"' in rewritten
    assert f'"{dest}"' in rewritten


def test_invoke_dispatches_agent_step_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[bool] = []

    def fake_main() -> int:
        called.append(True)
        return 0

    monkeypatch.setattr("agent.step_worker.main", fake_main)
    assert cli_main.run(["--ecc-worker", "agent.step_worker"]) == 0
    assert called == [True]
