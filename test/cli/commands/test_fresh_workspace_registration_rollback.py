from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.project import manifest_write


@pytest.mark.parametrize(
    "command", [["workspace", "create", "fresh"], ["run", "--workspace", "fresh"]]
)
@pytest.mark.parametrize("busy", [True, False])
def test_fresh_workspace_rolls_back_rejected_registration(
    command,
    busy,
    create_cli_project,
    manifest_stubs,
    flow_mocks,
    monkeypatch,
    capsys,
    plain_records,
):
    project = Path(create_cli_project())
    manifest_stubs.write(project, [])
    manifest = project / "project.json"
    before = manifest.read_bytes()
    calls = []

    def refuse_registration(_project, _mutate, *, blocking=True):
        calls.append(blocking)
        if busy and not blocking:
            raise BlockingIOError
        return False

    monkeypatch.setattr(manifest_write, "update_manifest", refuse_registration)
    args = [*command, "--project", str(project), "--no-wait", "--plain"]

    assert cli_main.run(args) == (20 if busy else 1)
    records = plain_records(capsys.readouterr().out)
    assert records[-1]["error"] == ("workspace_busy" if busy else "workspace_registration_failed")
    assert calls == [False]
    assert manifest.read_bytes() == before
    assert not (project / "fresh").exists()
