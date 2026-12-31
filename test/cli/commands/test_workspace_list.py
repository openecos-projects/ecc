import json
import shlex

import pytest

from chipcompiler.cli import main as cli_main


def test_workspace_list_missing_directories_preserve_archival(tmp_path, manifest_stubs, capsys):
    manifest_stubs.write(
        tmp_path,
        [
            manifest_stubs.entry(tmp_path, "latest"),
            manifest_stubs.entry(tmp_path, "previous", status="archived"),
        ],
    )

    assert cli_main.run(["workspace", "list", "--project", str(tmp_path), "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == [
        {
            "workspace_id": "latest",
            "status": "missing",
            "archived": False,
            "flow_state": "missing",
            "run_state": "idle",
            "path": str(tmp_path / "latest"),
            "active": True,
            "default": True,
        },
        {
            "workspace_id": "previous",
            "status": "archived",
            "archived": True,
            "flow_state": "missing",
            "run_state": "idle",
            "path": str(tmp_path / "previous"),
            "active": False,
            "default": False,
        },
    ]


def test_workspace_list_plain_from_project_subdirectory(
    tmp_path, manifest_stubs, monkeypatch, capsys, plain_records, create_flow_json
):
    manifest_stubs.write(tmp_path, [manifest_stubs.entry(tmp_path, "ws_0001", "not_started")])
    create_flow_json(tmp_path / "ws_0001", profile="main")
    monkeypatch.chdir(tmp_path / "rtl")

    assert cli_main.run(["workspace", "list", "--plain"]) == 0

    assert plain_records(capsys.readouterr().out) == [
        {
            "workspace_id": "ws_0001",
            "status": "success",
            "archived": "false",
            "flow_state": "success",
            "run_state": "idle",
            "path": str(tmp_path / "ws_0001"),
            "active": "true",
            "default": "true",
        }
    ]
    assert cli_main.run(["workspace", "list"]) == 0
    assert capsys.readouterr().out == f"ws_0001 (success) [default]  {tmp_path / 'ws_0001'}\n"


@pytest.mark.parametrize("error", ["manifest_required", "manifest_invalid"])
def test_workspace_list_requires_valid_manifest(tmp_path, capsys, error):
    if error == "manifest_invalid":
        (tmp_path / "project.json").write_text("{")
    assert cli_main.run(["workspace", "list", "--project", str(tmp_path), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)[0]["error"] == error


def test_workspace_list_isolates_runtime_and_ledger_errors(
    tmp_path, manifest_stubs, runtime_entry, create_flow_json, capsys, monkeypatch
):
    project = tmp_path / "project with spaces"
    ids = ("dead", "local", "remote", "broken", "badflow")
    dead = runtime_entry(project, "dead", live=False)
    registry = {
        "dead": dead,
        "local": runtime_entry(project, "local"),
        "remote": runtime_entry(project, "remote", host="elsewhere"),
        "broken": None,
    }
    manifest_stubs.write(
        project, [manifest_stubs.entry(project, i) for i in ids], runtime_processes=registry
    )
    create_flow_json(project / "dead", profile="main")
    (project / "badflow" / "home").mkdir(parents=True)
    (project / "badflow" / "home" / "flow.json").write_text("{")
    monkeypatch.chdir(project)
    assert cli_main.run(["workspace", "list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(r["workspace_id"], r["status"], r["run_state"], r["flow_state"]) for r in rows] == [
        ("dead", "orphaned", "orphaned", "success"),
        ("local", "running", "running", "missing"),
        ("remote", "running", "running_remote", "missing"),
        ("broken", "orphaned", "invalid_runtime", "missing"),
        ("badflow", "corrupt", "idle", "corrupt"),
    ]
    assert rows[0]["orphan_reason"] == "stale_local_process"
    assert shlex.split(rows[0]["reconcile_cmd"]) == [
        "ecc",
        "process",
        "reconcile",
        "--project",
        str(project),
        "--workspace",
        "dead",
        "--run-id",
        dead["run_id"],
    ]
    assert [row.get("host_id") for row in rows] == [None, None, "elsewhere", None, None]
    assert all("reconcile_cmd" not in row for row in rows[1:])
    assert rows[3]["runtime_issue"] == "runtime process entry is not a record"
    assert cli_main.run(["workspace", "list"]) == 0
    text = capsys.readouterr().out
    assert "local (running) [pid=42]" in text
    assert "remote (running) [remote]" in text
    assert f"\n  reconcile: {rows[0]['reconcile_cmd']}\n" in text
    assert f"\n  runtime issue: {rows[3]['runtime_issue']}\n" in text


def _ongoing(create_flow_json, workspace, run_id):
    create_flow_json(
        workspace,
        [
            {
                "name": "cts",
                "tool": "placeopt",
                "state": "Ongoing",
                "info": {"execution": {"schema_version": 1, "run_id": run_id}},
            }
        ],
    )


def _files(root):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_invalid_registration_does_not_block_unrelated_recovery(
    tmp_path, manifest_stubs, runtime_entry, create_flow_json, capsys
):
    entries = [manifest_stubs.entry(tmp_path, name) for name in ("A", "B")]
    dead = runtime_entry(tmp_path, "A", live=False)
    broken = dict(runtime_entry(tmp_path, "B"), pid=-1)
    manifest_stubs.write(tmp_path, entries, runtime_processes={"A": dead, "B": broken})
    _ongoing(create_flow_json, tmp_path / "A", dead["run_id"])
    create_flow_json(tmp_path / "B")
    args = ["--project", str(tmp_path), "--json"]
    assert cli_main.run(["workspace", "list", *args]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(r["workspace_id"], r["run_state"]) for r in rows] == [
        ("A", "orphaned"),
        ("B", "invalid_runtime"),
    ]
    for row in rows:
        assert ("reconcile_cmd" in row) == (row["workspace_id"] == "A")
        assert cli_main.run(["status", "--workspace", row["workspace_id"], *args]) == 0
        summary = json.loads(capsys.readouterr().out)[0]
        assert summary["run_state"] == row["run_state"]
        assert summary.get("reconcile_cmd") == row.get("reconcile_cmd")
    assert cli_main.run(["report", "project", *args]) == 0
    report = json.loads(capsys.readouterr().out)[0]
    assert [(r["run_state"], r["runtime"]["can_reconcile"]) for r in report["workspaces"]] == [
        ("orphaned", True),
        ("invalid_runtime", False),
    ]
    assert cli_main.run(shlex.split(rows[0]["reconcile_cmd"])[1:]) == 0
    assert json.loads((tmp_path / "project.json").read_text())["runtime_processes"] == {"B": broken}


@pytest.mark.parametrize(
    "damage", [b"{", b"{}", b'{"schema_version":99,"steps":[]}', "unknown_state", "missing"]
)
def test_workspace_list_only_offers_recovery_for_safe_ledger_or_missing_file(
    tmp_path, manifest_stubs, runtime_entry, create_flow_json, capsys, damage
):
    project = tmp_path / "project"
    entry = runtime_entry(project, "trial", live=False)
    manifest_stubs.write(
        project, [manifest_stubs.entry(project, "trial")], runtime_processes={"trial": entry}
    )
    workspace = project / "trial"
    _ongoing(create_flow_json, workspace, entry["run_id"])
    path = workspace / "home/flow.json"
    if damage == "missing":
        path.unlink()
    elif damage == "unknown_state":
        flow = json.loads(path.read_text())
        flow["steps"][0]["state"] = "BOGUS"
        path.write_text(json.dumps(flow))
    else:
        path.write_bytes(damage)
    before = _files(tmp_path)
    assert cli_main.run(["workspace", "list", "--project", str(project), "--json"]) == 0
    row = json.loads(capsys.readouterr().out)[0]
    assert row["run_state"] == "orphaned"
    assert row["flow_state"] == ("missing" if damage == "missing" else "corrupt")
    assert ("reconcile_cmd" in row) == (damage == "missing")
    assert _files(tmp_path) == before


def test_workspace_list_empty(tmp_path, manifest_stubs, capsys):
    manifest_stubs.write(tmp_path, [])
    args = ["workspace", "list", "--project", str(tmp_path)]

    assert cli_main.run([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert cli_main.run([*args, "--plain"]) == 0
    assert capsys.readouterr().out == ""
    assert cli_main.run(args) == 0
    assert capsys.readouterr().out == "No workspaces declared.\n"
