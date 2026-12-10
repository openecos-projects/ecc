import fcntl
import subprocess
import sys

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.project import manifest_write
from test.cli.project import test_managed_workspace_fork_cli

completed_source = test_managed_workspace_fork_cli.completed_source


@pytest.mark.parametrize("subcommand", ["fork", "import"])
def test_workspace_registration_refuses_busy_manifest_and_retries(completed_source, subcommand):
    project, source, _steps = completed_source
    kept_flow = project / "kept" / "home" / "flow.json"
    before_kept = None
    if subcommand == "import":
        kept = project / "kept"
        assert cli_main.run(["workspace", "fork", "source", "kept", "--project", str(project)]) == 0
        assert cli_main.run(["workspace", "delete", "kept", "--project", str(project)]) == 0
        args = ["kept", "--path", str(kept)]
        before_kept = kept_flow.read_bytes()
    else:
        args = ["source", "child"]
    command = ["workspace", subcommand, *args, "--project", str(project), "--no-wait", "--plain"]
    manifest = project / "project.json"
    before = manifest.read_bytes()
    before_source = (source / "home" / "flow.json").read_bytes()

    with manifest_write.manifest_lock(project):
        result = subprocess.run(
            [sys.executable, "-m", "chipcompiler.cli.main", *command],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 20, result.stdout + result.stderr
        assert "error=workspace_busy" in result.stdout
        assert manifest.read_bytes() == before
        assert not (project / "child").exists()
        assert not list(project.glob(".child.staging-*"))
        assert (source / "home" / "flow.json").read_bytes() == before_source
        if before_kept is not None:
            assert kept_flow.read_bytes() == before_kept

    assert cli_main.run(command) == 0


def test_fork_rolls_back_publication_when_manifest_write_fails(completed_source, monkeypatch):
    project, _, _steps = completed_source
    target = project / "child"
    manifest = project / "project.json"
    before = manifest.read_bytes()
    command = ["workspace", "fork", "source", "child", "--project", str(project), "--plain"]

    def fail_registration(_project, _mutator, *, dir_fd=None):
        assert target.is_dir()
        with (project / "child.lock").open("a") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False

    with monkeypatch.context() as patch:
        patch.setattr(manifest_write, "update_manifest_locked", fail_registration)
        assert cli_main.run(command) == 1

    assert not target.exists()
    assert manifest.read_bytes() == before
    assert cli_main.run(command) == 0
