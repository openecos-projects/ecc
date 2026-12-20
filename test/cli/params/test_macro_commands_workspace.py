from contextlib import contextmanager
from pathlib import Path

from chipcompiler.cli import main as cli_main
from test.cli.params.test_macro_commands import _Flow, _workspace, _write_manifest


def test_macro_set_workspace_returns_structured_error_on_corrupt_placements(
    capsys, create_cli_project, monkeypatch, plain_records
):
    project_dir = create_cli_project()
    workspace_dir = Path(project_dir) / "baseline"
    _write_manifest(project_dir)
    workspace = _workspace(workspace_dir)
    workspace.parameters.data["macro"] = {"placements": "not-a-list"}
    monkeypatch.setattr("chipcompiler.storage.workspace.load_workspace", lambda _path: workspace)
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _Flow)

    rc = cli_main.run(
        [
            "macro",
            "set",
            "u_ram0",
            "--x",
            "10",
            "--y",
            "20",
            "--orient",
            "R0",
            "--workspace",
            "baseline",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 1
    assert plain_records(capsys.readouterr().out)[0]["kind"] == "error"


def test_macro_set_workspace_reads_and_upserts_under_workspace_lock(
    capsys, create_cli_project, monkeypatch, plain_records
):
    project_dir = create_cli_project()
    workspace_dir = Path(project_dir) / "baseline"
    _write_manifest(project_dir)
    workspace = _workspace(workspace_dir)
    workspace.parameters.data["macro"] = {"placements": []}
    lock_events = []

    @contextmanager
    def spy_lock(_path):
        # Simulate another process committing u_ram0 just before this call holds the lock.
        lock_events.append("acquire")
        workspace.parameters.data["macro"] = {
            "placements": [{"instance": "u_ram0", "x": 1.0, "y": 2.0, "orientation": "R0"}]
        }
        try:
            yield
        finally:
            lock_events.append("release")

    def spy_load(_path):
        assert lock_events == ["acquire"], "workspace must be loaded after acquiring lock"
        return workspace

    monkeypatch.setattr("chipcompiler.utility.workspace_lock.workspace_lock", spy_lock)
    monkeypatch.setattr("chipcompiler.storage.workspace.load_workspace", spy_load)
    monkeypatch.setattr("chipcompiler.data.parameter.save_parameter", lambda _params: True)
    monkeypatch.setattr(
        "chipcompiler.data.workspace.refresh.refresh_workspace_config", lambda _ws: None
    )
    monkeypatch.setattr(
        "chipcompiler.data.flow.options.sync_flow_options_projection",
        lambda _ws, persist=True: None,
    )
    monkeypatch.setattr(
        "chipcompiler.data.workspace.macro_location.prune_macro_location_tcl",
        lambda _ws: None,
    )
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _Flow)
    monkeypatch.setattr("chipcompiler.engine.rerun.invalidate_from", lambda _flow, _step: [])

    rc = cli_main.run(
        [
            "macro",
            "set",
            "u_ram1",
            "--x",
            "10",
            "--y",
            "20",
            "--orient",
            "MX",
            "--workspace",
            "baseline",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 0
    assert lock_events == ["acquire", "release"]
    stored = workspace.parameters.data["macro"]["placements"]
    assert [entry["instance"] for entry in stored] == ["u_ram0", "u_ram1"]
    record = plain_records(capsys.readouterr().out)[0]
    assert '"u_ram0"' in record["placements"]
    assert '"u_ram1"' in record["placements"]


def test_macro_set_and_remove_workspace_reject_non_dict_placement_items(
    capsys, create_cli_project, monkeypatch, plain_records
):
    project_dir = create_cli_project()
    workspace_dir = Path(project_dir) / "baseline"
    _write_manifest(project_dir)
    workspace = _workspace(workspace_dir)
    workspace.parameters.data["macro"] = {"placements": ["bad"]}
    monkeypatch.setattr("chipcompiler.storage.workspace.load_workspace", lambda _path: workspace)
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _Flow)

    for cmd in (
        ["macro", "set", "u_ram0", "--x", "1", "--y", "2", "--orient", "R0"],
        ["macro", "remove", "u_ram0"],
    ):
        rc = cli_main.run([*cmd, "--workspace", "baseline", "--project", project_dir, "--plain"])
        assert rc == 1
        assert plain_records(capsys.readouterr().out)[0]["error"] == "invalid_value"


def test_macro_set_workspace_missing_directory_creates_no_lock_file(
    capsys, create_cli_project, plain_records
):
    project_dir = create_cli_project()
    _write_manifest(project_dir)
    lock_file = Path(project_dir) / "baseline.lock"

    rc = cli_main.run(
        [
            "macro",
            "set",
            "u_ram0",
            "--x",
            "1",
            "--y",
            "2",
            "--orient",
            "R0",
            "--workspace",
            "baseline",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 1
    assert plain_records(capsys.readouterr().out)[0]["error"] == "invalid_workspace"
    assert not lock_file.exists()
