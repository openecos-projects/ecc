import fcntl
import tomllib

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.command_handlers import macro, param
from chipcompiler.project.locking import MANIFEST_LOCK_FILENAME


def _check_exclusive(project):
    # Try the same lock on a second open file description, as a competing writer would.
    with (
        (project / MANIFEST_LOCK_FILENAME).open("a") as contender,
        pytest.raises(BlockingIOError),
    ):
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_macro_edits_lock_before_reading_the_placement_list(ready_project, monkeypatch):
    read = macro._project_placements

    def check_read(ctx):
        _check_exclusive(ready_project)
        return read(ctx)

    monkeypatch.setattr(macro, "_project_placements", check_read)
    scope = ["--project", str(ready_project), "--plain"]
    for name in ("first", "second"):
        args = ["macro", "set", name, "--x", "1", "--y", "2", "--orient", "R0"]
        assert cli_main.run([*args, *scope]) == 0
    assert cli_main.run(["macro", "remove", "first", *scope]) == 0
    data = tomllib.loads((ready_project / "ecc.toml").read_text())
    assert [row["instance"] for row in data["params"]["macro"]["placements"]] == ["second"]


def test_single_edits_hold_project_lock_through_publication(ready_project, monkeypatch):
    write = param.write_text_atomic
    writes = []

    def check_write(path, text):
        _check_exclusive(ready_project)
        writes.append(path)
        write(path, text)

    monkeypatch.setattr(param, "write_text_atomic", check_write)
    handoff = ready_project / "placements.tcl"
    handoff.write_text("placeInstance u_ram 4 5 R90\n")
    key = "placement:place.target_density"
    for args in (
        ["param", "set", key, "0.55"],
        ["param", "unset", key],
        ["macro", "import", str(handoff)],
        ["macro", "remove", "u_ram"],
    ):
        assert cli_main.run([*args, "--project", str(ready_project), "--plain"]) == 0
    assert writes == [str(ready_project / "ecc.toml")] * 4
