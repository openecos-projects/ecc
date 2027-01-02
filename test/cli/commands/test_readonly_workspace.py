"""Workspace selection and read-only CLI queries."""

import json
import os

import pytest

from chipcompiler.cli import main as cli_main


def _make_workspace(project_dir, name="ws"):
    ws = os.path.join(str(project_dir), name)
    os.makedirs(ws)
    return ws


class TestWorkspaceSelection:
    """--workspace names a managed workspace inside --project; the two
    options combine (no conflict) and read-only commands never load the
    workspace."""

    def test_status_resolves_workspace_inside_project(
        self, tmp_path, capsys, monkeypatch, plain_records
    ):
        monkeypatch.setattr(
            "chipcompiler.storage.workspace.load_workspace",
            lambda _path: pytest.fail("read-only commands must not load a workspace"),
        )

        rc = cli_main.run(["status", "--project", str(tmp_path), "--workspace", "w", "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["workspace_id"] == "w"
        assert record["status"] == "missing"
        assert record["workspace"] == str(tmp_path / "w")

    def test_log_rejects_run_id_as_a_workspace_selector(self, tmp_path, capsys):
        # --run-id once selected a workspace; now it selects a run's --events.
        rc = cli_main.run(["log", "--run-id", "r", "--workspace", "w", "--plain"])

        captured = capsys.readouterr()
        assert rc == 2
        assert "select --events" in captured.err
        assert captured.out == ""

    def test_config_resolves_workspace_inside_project(
        self, tmp_path, capsys, monkeypatch, plain_records
    ):
        monkeypatch.setattr(
            "chipcompiler.storage.workspace.load_workspace",
            lambda _path: pytest.fail("read-only commands must not load a workspace"),
        )

        rc = cli_main.run(["config", "--project", str(tmp_path), "--workspace", "w", "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "missing_config"


class TestInvalidWorkspace:
    @pytest.mark.parametrize("command", (["status"], ["log"], ["config"]))
    def test_absolute_workspace_path_is_selected(self, tmp_path, capsys, command, plain_records):
        absent = str(tmp_path / "absent")

        rc = cli_main.run([*command, "--workspace", absent, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        if command == ["status"]:
            assert rc == 1
            assert record["workspace_id"] == "absent"
            assert record["status"] == "missing"
            assert record["workspace"] == absent
        elif command == ["log"]:
            assert rc == 0
            assert record["log_status"] == "no_logs"
            assert record["workspace"] == absent
        else:
            assert rc == 1
            assert record["error"] == "missing_config"


class TestWorkspaceViews:
    def test_status_reads_flow_json(self, tmp_path, capsys, create_flow_json, plain_records):
        from test.cli.conftest import create_step_dir

        ws = _make_workspace(tmp_path)
        create_flow_json(ws, profile="inspect")
        create_step_dir(ws, "cts", "placeopt")

        rc = cli_main.run(["status", "--project", str(tmp_path), "--workspace", "ws", "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert records[0]["workspace"] == ws
        assert records[0]["workspace_id"] == "ws"
        assert any(r.get("step") == "cts" for r in records[1:])

    def test_log_reads_step_log(self, tmp_path, capsys, create_flow_json, plain_records):
        from test.cli.conftest import create_step_dir

        ws = _make_workspace(tmp_path)
        create_flow_json(ws, profile="inspect")
        create_step_dir(
            ws,
            "synthesis",
            "yosys",
            subdirs=["log"],
            files={"log/synthesis.log": "Error: bad thing\n"},
        )

        rc = cli_main.run(
            ["log", "synthesis", "--project", str(tmp_path), "--workspace", "ws", "--plain"]
        )

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert any("bad thing" in r.get("line", "") for r in records)

    def test_config_step_view(self, tmp_path, capsys, create_flow_json, plain_records):
        from test.cli.conftest import create_cts_workspace_config

        ws = _make_workspace(tmp_path)
        create_flow_json(ws, profile="inspect")
        create_cts_workspace_config(ws)

        rc = cli_main.run(
            ["config", "cts", "--project", str(tmp_path), "--workspace", "ws", "--plain"]
        )

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert any(r.get("step") == "cts" for r in records)


@pytest.mark.parametrize(
    "command",
    [
        ["workspace", "list", "--json"],
        ["status", "--json"],
        ["report", "project", "--json"],
        ["report", "qor", "--json"],
        ["project", "doctor", "--json"],
        ["project", "show", "--plain"],
    ],
)
@pytest.mark.parametrize("existing_locks", [True, False])
def test_queries_never_replay_a_pending_import(
    tmp_path, command, capsys, monkeypatch, create_flow_json, existing_locks
):
    from chipcompiler.project.locking import MANIFEST_LOCK_FILENAME
    from test.cli.project.test_import_recovery import _crash_import_at_manifest, _init_project

    project = tmp_path / "project"
    _init_project(project)
    create_flow_json(project / "baseline", profile="main")
    source = tmp_path / "new.v"
    source.write_text("module new_demo; endmodule\n")
    _crash_import_at_manifest(project, (source,))
    if existing_locks:
        (project / "baseline.lock").touch()
    else:
        (project / MANIFEST_LOCK_FILENAME).unlink(missing_ok=True)
    monkeypatch.chdir(project / "baseline")

    def snapshot():
        return {
            path.relative_to(project): (
                path.stat().st_mtime_ns,
                path.read_bytes() if path.is_file() else None,
            )
            for path in [project, *project.rglob("*")]
        }

    before = snapshot()
    assert cli_main.run(command) == 1
    assert "recovery is pending" in capsys.readouterr().out
    assert snapshot() == before


@pytest.mark.parametrize("command", [["workspace", "list"], ["status"], ["report", "project"]])
def test_queries_share_one_merged_ledger_per_workspace(
    tmp_path, manifest_stubs, create_flow_json, command, monkeypatch, capsys
):
    from chipcompiler.data.flow.document import STEP_RESULTS_DIGEST_FIELD
    from chipcompiler.data.step.results import persist_step_results, results_digest
    from chipcompiler.project import ledger

    manifest_stubs.write(tmp_path, [manifest_stubs.entry(tmp_path, "trial")])
    root = tmp_path / "trial"
    create_flow_json(root, [{"name": "cts", "tool": "placeopt", "state": "Success"}])
    path = root / "home/flow.json"
    flow = json.loads(path.read_text())
    flow[STEP_RESULTS_DIGEST_FIELD] = results_digest(flow["steps"])
    path.write_text(json.dumps(flow))
    step = flow["steps"][0]
    (root / step["directory"]).mkdir()
    persist_step_results(root, [{**step, "state": "Incomplete"}])
    reads = []
    read = ledger._bounded_object

    def tracked_read(path, max_bytes):
        reads.append(path.name)
        return read(path, max_bytes)

    monkeypatch.setattr(ledger, "_bounded_object", tracked_read)
    assert cli_main.run([*command, "--project", str(tmp_path), "--json"]) == 0
    first = json.loads(capsys.readouterr().out)[0]
    row = first["workspaces"][0] if command[0] == "report" else first
    assert (row["status"], row["flow_state"], row["run_state"]) == ("failed", "failed", "idle")
    assert reads == ["flow.json", "state.json"]


def test_bad_registered_categories_are_isolated_across_queries(
    tmp_path, manifest_stubs, runtime_entry, create_flow_json, write_workspace_qor, capsys
):
    bad = {"missing": None, "unknown": "BOGUS", "wrong_type": ["CHECKER"]}
    names = ["healthy", *bad]
    manifest_stubs.write(
        tmp_path,
        [manifest_stubs.entry(tmp_path, name) for name in names],
        runtime_processes={name: runtime_entry(tmp_path, name, live=False) for name in bad},
    )
    for name in names:
        root = tmp_path / name
        create_flow_json(root, [{"name": "drc", "tool": "ecc", "state": "Success"}])
        path = root / "home/flow.json"
        raw = json.loads(path.read_text())
        write_workspace_qor(root, raw, 80)
        step = raw["steps"][0]
        if name == "missing":
            del step["category"]
        else:
            step["category"] = bad.get(name, "checker")
        path.write_text(json.dumps(raw))

    args = ["--project", str(tmp_path), "--json"]
    assert cli_main.run(["workspace", "list", *args]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["workspace_id"] for row in rows] == names
    assert cli_main.run(["report", "project", *args]) == 0
    report = json.loads(capsys.readouterr().out)[0]
    matrix = {row["workspace_id"]: row for row in report["workspaces"]}
    assert matrix["healthy"]["steps"][0]["category"] == "CHECKER"
    assert matrix["healthy"]["qor"]["score"] == 80
    for row in rows:
        name = row["workspace_id"]
        assert cli_main.run(["status", "--workspace", name, *args]) == int(name in bad)
        summary = json.loads(capsys.readouterr().out)[0]
        result = matrix[name]
        for view in (row, summary, result):
            assert view["flow_state"] == ("corrupt" if name in bad else "success")
            assert "reconcile_cmd" not in view
        if name in bad:
            assert result["runtime"]["can_reconcile"] is False
            assert result["qor"]["availability"] == "stale"
            assert (result["flow_status"], result["steps"], result["qor"]["score"]) == (
                "invalid",
                [],
                None,
            )
            assert f"{name}: flow invalid" in report["warnings"]


@pytest.mark.parametrize("directory", [None, "../outside"])
def test_checker_with_invalid_directory_does_not_reopen_flow_or_break_other_rows(
    tmp_path, manifest_stubs, create_flow_json, monkeypatch, capsys, directory
):
    from chipcompiler.data.step import directories

    def forbidden(*args, **kwargs):
        raise AssertionError("must not bypass unified reader")

    monkeypatch.setattr("chipcompiler.data.flow.document.load_flow_document", forbidden)
    scan = directories._directory_names

    def scan_valid_only(root):
        assert root != tmp_path / "broken", "fallback must not scan unrelated directories"
        return scan(root)

    monkeypatch.setattr(directories, "_directory_names", scan_valid_only)
    ids = ["broken", "healthy"]
    manifest_stubs.write(tmp_path, [manifest_stubs.entry(tmp_path, i) for i in ids])
    for name in ids:
        create_flow_json(tmp_path / name, [{"name": "drc", "tool": "ecc", "state": "Success"}])
    path = tmp_path / "broken/home/flow.json"
    raw = json.loads(path.read_text())
    step = raw["steps"][0]
    if directory is None:
        del step["directory"]
    else:
        step["directory"] = directory
    path.write_text(json.dumps(raw))
    assert cli_main.run(["report", "project", "--project", str(tmp_path), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)[0]
    assert [
        (r["workspace_id"], r["steps"][0]["checker"]["availability"]) for r in report["workspaces"]
    ] == [
        ("broken", "invalid"),
        ("healthy", "missing"),
    ]


class TestReadOnly:
    def test_invocation_writes_nothing(self, tmp_path, capsys, create_flow_json):
        from test.cli.conftest import create_step_dir

        ws = _make_workspace(tmp_path)
        create_flow_json(ws, profile="inspect")
        create_step_dir(
            ws,
            "synthesis",
            "yosys",
            subdirs=["log"],
            files={"log/synthesis.log": "ok\n"},
        )

        def snapshot():
            return sorted(
                os.path.join(root, name) for root, _dirs, files in os.walk(ws) for name in files
            )

        before = snapshot()
        cli_main.run(["status", "--project", str(tmp_path), "--workspace", "ws"])
        cli_main.run(["log", "synthesis", "--project", str(tmp_path), "--workspace", "ws"])
        cli_main.run(["config", "--project", str(tmp_path), "--workspace", "ws"])

        assert snapshot() == before


class TestUnknownStepErrors:
    """unknown_step failures carry the standard error-record shape so the
    text renderer prints a readable message instead of empty fields."""

    def test_config_unknown_step_text(self, tmp_path, capsys, create_flow_json):
        ws = _make_workspace(tmp_path)
        create_flow_json(ws, profile="inspect")

        rc = cli_main.run(["config", "nope", "--project", str(tmp_path), "--workspace", "ws"])

        assert rc == 1
        out = capsys.readouterr().out
        assert "[error]" in out
        assert "unknown_step" in out
        assert "nope" in out

    def test_config_unknown_step_plain(self, tmp_path, capsys, create_flow_json, plain_records):
        ws = _make_workspace(tmp_path)
        create_flow_json(ws, profile="inspect")

        rc = cli_main.run(
            ["config", "nope", "--project", str(tmp_path), "--workspace", "ws", "--plain"]
        )

        assert rc == 1
        record = plain_records(capsys.readouterr().out)[0]
        assert record["kind"] == "error"
        assert record["error"] == "unknown_step"
        assert record["step"] == "nope"

    def test_log_unknown_step_plain(self, tmp_path, capsys, create_flow_json, plain_records):
        ws = _make_workspace(tmp_path)
        create_flow_json(ws, profile="inspect")

        rc = cli_main.run(
            ["log", "nope", "--project", str(tmp_path), "--workspace", "ws", "--plain"]
        )

        assert rc == 1
        record = plain_records(capsys.readouterr().out)[0]
        assert record["kind"] == "error"
        assert record["error"] == "unknown_step"
