import io
import sys

import pytest

from chipcompiler.cli import main as cli_main


def test_run_help_on_ascii_stdout(monkeypatch):
    with io.TextIOWrapper(io.BytesIO(), encoding="ascii", write_through=True) as output:
        monkeypatch.setattr(sys, "stdout", output)
        assert cli_main.run(["run", "--help"]) == 0
        assert b"set_requires_fresh_run" in output.buffer.getvalue()


def test_unrated_workspace_on_ascii_stdout(tmp_path, manifest_stubs, monkeypatch):
    workspace = tmp_path / "baseline"
    workspace.mkdir()
    manifest_stubs.write(tmp_path, [manifest_stubs.entry(tmp_path, "baseline")])

    with io.TextIOWrapper(io.BytesIO(), encoding="ascii", write_through=True) as output:
        monkeypatch.setattr(sys, "stdout", output)
        assert cli_main.run(["report", "project", "--project", str(tmp_path)]) == 0
        assert b"baseline" in output.buffer.getvalue()


@pytest.mark.parametrize(
    "command",
    [
        ["macro", "set"],
        ["macro", "import"],
        ["param", "set"],
        ["edit", "apply"],
        ["edit", "reset"],
        ["signoff", "export"],
        ["workspace", "create"],
    ],
)
def test_help_on_ascii_stdout(command, monkeypatch):
    # Markdown list bullets and rich's truncated option names are both
    # non-ASCII; neither may reach an ASCII stdout (#654).
    with io.TextIOWrapper(io.BytesIO(), encoding="ascii", write_through=True) as output:
        monkeypatch.setattr(sys, "stdout", output)
        assert cli_main.run([*command, "--help"]) == 0
        assert output.buffer.getvalue()


def test_flow_status_on_ascii_stdout(create_cli_project, monkeypatch):
    with io.TextIOWrapper(io.BytesIO(), encoding="ascii", write_through=True) as output:
        monkeypatch.setattr(sys, "stdout", output)
        rc = cli_main.run(["flow", "status", "--project", create_cli_project(), "--disable", "cts"])
        captured = output.buffer.getvalue()

    assert rc == 0
    assert b"rtl2gds - 20 of 22 steps enabled" in captured


def test_flow_edit_on_ascii_stdout(create_cli_project, monkeypatch):
    project_dir = create_cli_project()
    with io.TextIOWrapper(io.BytesIO(), encoding="ascii", write_through=True) as output:
        monkeypatch.setattr(sys, "stdout", output)
        rc = cli_main.run(["flow", "edit", "--project", project_dir, "--disable", "cts", "--yes"])
        captured = output.buffer.getvalue()

    assert rc == 0
    assert b"+ wrote [flow] to" in captured
