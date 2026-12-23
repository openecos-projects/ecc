from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.engine import create_workspace_from_spec
from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
from chipcompiler.project.manifest import load_manifest
from test.cli.project.test_project_reconcile import _project_and_spec


@pytest.mark.parametrize("external", [True, False])
def test_refresh_retains_sibling_and_registers_local_backups_only(
    tmp_path, minimal_ics55_pdk_factory, capsys, plain_records, external
):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    workspace = (tmp_path if external else project) / "original"
    create_workspace_from_spec(workspace, spec, bindings)
    (workspace / "old-output").write_text("previous generation")
    scope = ["--project", str(project), "--plain"]
    (project / "gcd.v").write_text("module gcd(input clk); endmodule\n")
    assert cli_main.run(["project", "add", "design.rtl", "gcd.v", *scope]) == 0
    assert cli_main.run(["workspace", "import", "original", "--path", str(workspace), *scope]) == 0
    capsys.readouterr()

    args = ["workspace", "refresh", "original", "--force", "--keep-backup", *scope]
    assert cli_main.run(args) == 0
    records = plain_records(capsys.readouterr().out)
    assert not [record for record in records if record.get("kind") == "error"]
    assert records[-1]["status"] == "refreshed"
    backup = Path(records[-1]["backup"])
    assert backup.parent == workspace.parent
    assert (backup / "old-output").read_text() == "previous generation"
    assert read_engineering_snapshot_from_directory(backup)["workspaceRevision"] == 1
    assert read_engineering_snapshot_from_directory(workspace)["workspaceRevision"] == 2
    entry = load_manifest(str(project)).find_workspace(backup.name)
    if external:
        assert entry is None
    else:
        assert entry is not None and entry.status == "archived"
