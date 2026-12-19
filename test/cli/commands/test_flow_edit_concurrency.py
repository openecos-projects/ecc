import json
from contextlib import contextmanager
from pathlib import Path

from chipcompiler.cli import main
from chipcompiler.cli.command_handlers import flow_selection


def test_concurrent_flow_edit_keeps_the_newer_selection(capsys, create_cli_project, monkeypatch):
    directory = create_cli_project()
    path = Path(directory) / "ecc.toml"
    lock = flow_selection.manifest_lock
    changed = []

    @contextmanager
    def concurrent_edit(project_dir):
        with lock(project_dir) as fd:
            from chipcompiler.cli.project.toml_edit import set_scoped_key

            text = set_scoped_key(path.read_text(), "flow", "max_parallel_steps", 7)
            path.write_text(text)
            changed.append(text)
            yield fd

    monkeypatch.setattr(flow_selection, "manifest_lock", concurrent_edit)
    result = main.run(
        ["flow", "edit", "--project", directory, "--json", "--disable", "cts", "--yes"]
    )
    assert result == 1
    records = json.loads(capsys.readouterr().out)
    assert "changed during selection" in records[0]["reason"]
    assert changed == [path.read_text()]
