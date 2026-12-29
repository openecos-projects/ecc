"""JSON clients can distinguish accepted configuration from native capability."""

import json

from chipcompiler.cli import main as cli_main
from chipcompiler.data.config_params import irt
from test.cli.project import test_managed_workspace_fork_cli

completed_source = test_managed_workspace_fork_cli.completed_source
TIMING = "route.RT.-enable_timing"


def _rows(capsys, *args):
    capsys.readouterr()
    assert cli_main.run(["param", *args, "--json"]) == 0
    return {row["param"]: row for row in json.loads(capsys.readouterr().out)}


def _check(rows):
    row = rows[TIMING]
    assert row["firstAffected"] == "routing"
    assert row["support"] == {
        "schemaVersion": 1,
        "catalogued": True,
        "native": "unsupported",
        "basis": "source",
        "sourceVersion": irt.SOURCE_VERSION,
        "consumption": "unknown",
        "improved": None,
        "recommendable": False,
    }


def test_no_project_catalog_and_show_agree(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    rows = _rows(capsys, "list", "--all")
    _check(rows)
    _check(_rows(capsys, "show", TIMING))
    assert rows["route.RT.-thread_number"]["support"]["native"] == "supported"
    assert rows["route.bottom_layer"]["firstAffected"] == "pre_floorplan"
    assert rows["qor.profile"]["firstAffected"] is None


def test_unsupported_native_option_is_still_round_trippable(ready_project, capsys):
    target = ["--project", str(ready_project)]
    assert cli_main.run(["param", "set", TIMING, "1", *target, "--plain"]) == 0
    for command in (["show", TIMING], ["list", "--step", "routing"]):
        rows = _rows(capsys, *command, *target)
        _check(rows)
        assert rows[TIMING]["value"] == "1"


def test_workspace_queries_share_the_actual_step_boundary(completed_source, capsys):
    project, source, _ = completed_source
    target = ["--project", str(project), "--workspace", source.name]
    ledger = source / "home/flow.json"
    before = ledger.read_bytes()
    listed = _rows(capsys, "list", "--step", "routing", "--all", *target)
    _check(listed)
    _check(_rows(capsys, "show", TIMING, *target))
    assert listed["route.bottom_layer"]["firstAffected"] == "pre_floorplan"
    assert ledger.read_bytes() == before


def test_fixed_outline_removes_automatic_utilization_suggestions(ready_project, capsys):
    target = ["--project", str(ready_project)]
    key = "floorplan.core_util"
    mode = "floorplan.die_builder.mode"
    assert _rows(capsys, "show", key, *target)[key]["support"]["recommendable"]
    assert cli_main.run(["param", "set", mode, "die_size", *target, "--plain"]) == 0
    for command in (["show", key], ["list", "--step", "pre_floorplan", "--all"]):
        row = _rows(capsys, *command, *target)[key]
        assert row["firstAffected"] == "pre_floorplan"
        assert not row["support"]["recommendable"]
    assert cli_main.run(["param", "set", key, "0.51", *target, "--plain"]) == 0
    assert _rows(capsys, "show", key, *target)[key]["value"] == 0.51
    assert _rows(capsys, "show", mode, *target)[mode]["value"] == "die_size"
