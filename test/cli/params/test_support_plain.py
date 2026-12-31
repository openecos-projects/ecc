"""The Studio line protocol exposes the same facts as the typed parameter catalog."""

import json
from types import SimpleNamespace

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.command_handlers.workspace_params import _list_workspace_params
from chipcompiler.cli.core.line_records import json_literal, serialize_line_records
from chipcompiler.cli.core.types import CommandContext, OutputMode
from chipcompiler.data.workspace.models import Flow, Workspace
from chipcompiler.data.workspace.paths import workspace_config_paths
from test.analysis.quality.parameters import conftest as evidence
from test.analysis.quality.parameters.test_consumption import _commit_irt
from test.cli.project import test_managed_workspace_fork_cli

completed_source = test_managed_workspace_fork_cli.completed_source
parameter_workspace = evidence.parameter_workspace


def _compare(plain, typed):
    rows = {}
    for line, row in zip(plain, typed, strict=True):
        name = row["param"]
        key = line.get("id", line.get("param"))
        assert name in (key, f"{line.get('step_id')}:{key}")
        assert line["support_literal"] == json_literal(row["support"])
        assert line.get("first_affected") == row["firstAffected"]
        if row["firstAffected"] is None:
            assert "first_affected" not in line
        rows[name] = line
    assert rows
    return rows


def _lists(capsys, plain_records, *args):
    capsys.readouterr()
    assert cli_main.run(["param", "list", *args, "--plain"]) == 0
    plain = capsys.readouterr().out
    assert cli_main.run(["param", "list", *args, "--json"]) == 0
    typed = json.loads(capsys.readouterr().out)
    rows = _compare(plain_records(plain), typed)
    return plain, rows


def test_static_catalog_retains_typed_native_evidence_without_workspace_reads(
    tmp_path, monkeypatch, capsys, plain_records
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "chipcompiler.analysis.quality.parameters.consumption.observed_parameters",
        lambda _: pytest.fail("static catalog tried to read a native receipt"),
    )
    text, rows = _lists(capsys, plain_records, "--all")
    assert all(line.startswith("record=parameter id=") for line in text.splitlines())
    assert all(
        json.loads(row["support_literal"])["consumption"] == "unknown" for row in rows.values()
    )
    unsupported = rows["route.RT.-enable_timing"]
    assert unsupported["first_affected"] == "routing"
    assert json.loads(unsupported["support_literal"])["native"] == "unsupported"
    assert json.loads(rows["timing_opt.hold_margin"]["support_literal"])["native"] == "supported"
    assert "first_affected" not in rows["qor.profile"]


def test_project_and_qualified_step_lists_respect_current_outline(
    ready_project, capsys, plain_records
):
    target = ["--project", str(ready_project)]
    assert (
        cli_main.run(["param", "set", "floorplan.die_builder.mode", "die_size", *target, "--plain"])
        == 0
    )
    text, rows = _lists(capsys, plain_records, *target)
    assert all(line.startswith("param=") for line in text.splitlines())
    assert not json.loads(rows["floorplan.core_util"]["support_literal"])["recommendable"]
    assert rows["placement:place.target_density"]["first_affected"] == "placement"
    _, step = _lists(capsys, plain_records, *target, "--step", "placement", "--all")
    assert step["place.target_density"]["first_affected"] == "placement"
    _, routing = _lists(capsys, plain_records, *target, "--step", "routing")
    assert routing["route.bottom_layer"]["first_affected"] == "pre_floorplan"


def test_workspace_all_and_scoped_lists_preserve_values_and_flow(
    completed_source, capsys, plain_records
):
    project, source, _ = completed_source
    target = ["--workspace", source.name, "--project", str(project), "--all"]
    ledger = source / "home/flow.json"
    before = ledger.read_bytes()
    text, all_rows = _lists(capsys, plain_records, *target)
    assert all(line.startswith("record=parameter id=") for line in text.splitlines())
    _, routing = _lists(capsys, plain_records, *target, "--step", "routing")
    row = routing["route.bottom_layer"]
    assert row["first_affected"] == "pre_floorplan"
    assert row["step_id"] == "routing"
    assert row["value_literal"] == all_rows["route.bottom_layer"]["value_literal"]
    _, placement = _lists(capsys, plain_records, *target, "--step", "placement")
    assert placement["place.target_density"]["step_id"] == "placement"
    assert ledger.read_bytes() == before


@pytest.mark.parametrize(("issue", "expected"), [("", "observed"), ("checksum", "unknown")])
def test_irt_receipt_is_bound_to_the_current_value_and_generation(
    parameter_workspace, plain_records, issue, expected
):
    key = "route.RT.-thread_number"
    evidence_ws = parameter_workspace(extra_steps={"routing": "ecc"}, explicit={key: "6"})
    _commit_irt(evidence_ws, issue)
    root = evidence_ws.path
    route = workspace_config_paths(root)["routing"]
    workspace = Workspace(
        root,
        flow=Flow(data=json.loads((root / "home/flow.json").read_bytes())),
        config={"routing": route},
    )

    def listed(mode):
        ctx = CommandContext(
            project_dir=str(root.parent),
            project=None,
            run_dir=str(root),
            run_id=root.name,
            output_mode=mode,
        )
        request = SimpleNamespace(step="routing", all=True)
        return _list_workspace_params(request, ctx, workspace).records

    for current, consumption in (("6", expected), ("9", "unknown")):
        route.write_text(json.dumps({"RT": {"-thread_number": current}}), encoding="utf-8")
        plain = plain_records(serialize_line_records(listed(OutputMode.PLAIN)))
        rows = _compare(plain, listed(OutputMode.JSON))
        support = json.loads(rows[key]["support_literal"])
        assert json.loads(rows[key]["value_literal"]) == current
        assert support["consumption"] == consumption
        assert support["improved"] is None
