"""Direct ecc.toml writers hold the project lock across their whole edit."""

import fcntl
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.command_handlers import pdk, project_config
from chipcompiler.cli.project import flow_selection as flow_selection_project
from chipcompiler.project.locking import MANIFEST_LOCK_FILENAME


def _check_exclusive(project: Path) -> None:
    # Try the same lock on a second open file description, as a competing writer would.
    with (
        (project / MANIFEST_LOCK_FILENAME).open("a") as contender,
        pytest.raises(BlockingIOError),
    ):
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _legacy(project: Path) -> Path:
    (project / "project.json").unlink()
    return project


def _probe_publication(monkeypatch, module, project: Path) -> None:
    write = module.write_text_atomic

    def check_write(path, text):
        _check_exclusive(project)
        write(path, text)

    monkeypatch.setattr(module, "write_text_atomic", check_write)


def test_pdk_set_root_holds_the_project_lock(fresh_project, tmp_path, monkeypatch):
    project = _legacy(fresh_project)
    _probe_publication(monkeypatch, pdk, project)

    rc = cli_main.run(
        ["pdk", "set-root", str(tmp_path / "pdk"), "--project", str(project), "--plain"]
    )

    assert rc == 0


def test_project_set_holds_the_project_lock(fresh_project, monkeypatch):
    project = _legacy(fresh_project)
    _probe_publication(monkeypatch, project_config, project)

    rc = cli_main.run(
        ["project", "set", "design.rtl", "demo.v", "--project", str(project), "--plain"]
    )

    assert rc == 0


def test_project_unset_holds_the_project_lock(fresh_project, monkeypatch):
    project = _legacy(fresh_project)
    assert (
        cli_main.run(
            ["project", "set", "design.rtl", "demo.v", "--project", str(project), "--plain"]
        )
        == 0
    )
    _probe_publication(monkeypatch, project_config, project)

    rc = cli_main.run(["project", "unset", "design.rtl", "--project", str(project), "--plain"])

    assert rc == 0


def test_project_add_holds_the_project_lock(fresh_project, monkeypatch):
    project = _legacy(fresh_project)
    _probe_publication(monkeypatch, project_config, project)

    rc = cli_main.run(
        ["project", "add", "design.rtl", "demo.v", "--project", str(project), "--plain"]
    )

    assert rc == 0


def test_flow_edit_write_holds_the_project_lock(create_cli_project, monkeypatch):
    project = Path(create_cli_project())
    write = flow_selection_project.write_flow_selection

    def check_write(*args, **kwargs):
        _check_exclusive(project)
        return write(*args, **kwargs)

    monkeypatch.setattr(flow_selection_project, "write_flow_selection", check_write)

    rc = cli_main.run(
        [
            "flow",
            "edit",
            "--project",
            str(project),
            "--disable",
            "cts",
            "--enable",
            "diff_opt",
            "--yes",
        ]
    )

    assert rc == 0
