import io
import sys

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
