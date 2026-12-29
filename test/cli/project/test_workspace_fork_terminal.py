"""Terminal selection and parameter editing after a managed workspace fork."""

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data import load_workspace
from chipcompiler.engine.snapshot.store import (
    read_engineering_snapshot_from_directory,
)
from chipcompiler.project import load_project_manifest
from test.cli.project import test_managed_workspace_fork_cli

completed_source = test_managed_workspace_fork_cli.completed_source


_ENTER = "\r"
_DOWN = "\x1b[B"
_CLEAR = "\x15"


def _place_index(steps):
    return next(index for index, step in enumerate(steps) if step.name == "placement")


def test_a_fork_chosen_in_the_terminal_is_registered_with_its_lineage(
    completed_source, scripted_terminal
):
    project, _source, steps = completed_source
    place = _place_index(steps)
    # The only source, rerun from place, the suggested name, fork.
    scripted_terminal([_ENTER, _DOWN * place, _ENTER, _ENTER, "y"])

    assert cli_main.run(["workspace", "fork", "--project", str(project)]) == 0

    entry = load_project_manifest(project)["workspaces"][-1]
    assert (entry["workspace_id"], entry["branch_from"]) == (
        "source-1",
        {"source_workspace_id": "source", "source_step": "placement"},
    )
    snapshot = read_engineering_snapshot_from_directory(project / "source-1")
    assert [step["state"] for step in snapshot["flow"]["steps"]] == [
        *["Success"] * place,
        *["Unstart"] * (len(steps) - place),
    ]


def test_a_fork_can_open_its_parameters_right_away(completed_source, scripted_terminal, capsys):
    project, _source, steps = completed_source
    scripted_terminal([_DOWN * _place_index(steps), _ENTER, _CLEAR, "trial", _ENTER, "e", "q"])

    assert cli_main.run(["workspace", "fork", "source", "--project", str(project)]) == 0

    assert (project / "trial" / "home").is_dir()
    assert "cancelled" in capsys.readouterr().out


def test_a_fork_offers_only_the_parameters_of_the_steps_it_reruns(completed_source):
    from chipcompiler.cli.command_handlers.param_edit import workspace_rows
    from chipcompiler.cli.core.types import CommandContext, CommandResult, OutputMode
    from chipcompiler.data.step_parameters import split_step_key
    from chipcompiler.params import lookup_schema, workspace_param_step

    project, _source, _steps = completed_source
    fork = [
        "workspace",
        "fork",
        "source",
        "branch",
        "--project",
        str(project),
        "--from",
        "placement",
    ]
    assert cli_main.run(fork) == 0
    ctx = CommandContext(
        project_dir=str(project),
        project=str(project),
        run_dir=str(project / "branch"),
        run_id="branch",
        output_mode=OutputMode.TEXT,
        project_state="manifest",
    )

    rows = workspace_rows(ctx, steps=["placement", "cts"])

    assert not isinstance(rows, CommandResult)
    keys = [split_step_key(row.param) for row in rows]
    branch = load_workspace(project / "branch")
    affected = {workspace_param_step(lookup_schema(param), branch, step) for step, param in keys}
    assert affected <= {"placement", "cts", None}
    assert {"placement:place.target_density", "cts.max_fanout"} <= {row.param for row in rows}


def test_workspace_parameters_edited_in_the_terminal_change_only_that_workspace(
    completed_source, scripted_terminal
):
    from chipcompiler.params import workspace_param_diff

    project, source, _steps = completed_source
    fork = [
        "workspace",
        "fork",
        "source",
        "branch",
        "--project",
        str(project),
        "--from",
        "placement",
    ]
    assert cli_main.run(fork) == 0
    scripted_terminal(["/", "target_density", _ENTER, _ENTER, _CLEAR, "0.65", _ENTER, "s", "y"])

    edit = [
        "param",
        "edit",
        "--project",
        str(project),
        "--workspace",
        "branch",
        "--step",
        "placement",
    ]
    assert cli_main.run(edit) == 0

    branch = workspace_param_diff(load_workspace(project / "branch"))
    assert [(record["key"], record["step"], record["value"]) for record in branch] == [
        ("place.target_density", "placement", 0.65)
    ]
    assert workspace_param_diff(load_workspace(source)) == []


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ([], "workspace_fork_requires_terminal"),
        (["source"], "workspace_fork_requires_terminal"),
        (["source", "--from", "placement"], "workspace_fork_requires_target"),
    ],
)
def test_a_fork_without_target_is_chosen_only_in_a_terminal(completed_source, capsys, args, error):
    project, _source, _steps = completed_source

    assert cli_main.run(["workspace", "fork", *args, "--project", str(project)]) == 1
    assert error in capsys.readouterr().out


def test_without_source_the_picker_offers_every_workspace(completed_source, scripted_terminal):
    project, _source, steps = completed_source
    place = _place_index(steps)
    fork = [
        "workspace",
        "fork",
        "source",
        "branch",
        "--project",
        str(project),
        "--from",
        "placement",
    ]
    assert cli_main.run(fork) == 0
    # Two workspaces and none selected: fork the second one, branch, from place.
    scripted_terminal([_DOWN, _ENTER, _DOWN * place, _ENTER, _ENTER, "y"])

    assert cli_main.run(["workspace", "fork", "--project", str(project)]) == 0

    entry = load_project_manifest(project)["workspaces"][-1]
    assert (entry["workspace_id"], entry["branch_from"]) == (
        "branch-1",
        {"source_workspace_id": "branch", "source_step": "placement"},
    )


def test_a_project_without_workspaces_has_nothing_to_fork(tmp_path, capsys):
    project = tmp_path / "project"
    assert cli_main.run(["init", str(project)]) == 0
    capsys.readouterr()

    assert cli_main.run(["workspace", "fork", "--project", str(project)]) == 1
    assert "workspace_fork_no_source" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("removed", "reason"),
    [
        ("flow.json", "source cannot be forked: it has no flow steps"),
        ("engineering-snapshot.json", "source cannot be forked: it has no Engineering Snapshot"),
    ],
)
def test_a_source_given_on_the_command_line_is_refused_as_the_picker_would(
    completed_source, scripted_terminal, capsys, removed, reason
):
    project, source, _steps = completed_source
    (source / "home" / removed).unlink()
    scripted_terminal([])

    assert cli_main.run(["workspace", "fork", "source", "--project", str(project)]) == 1

    out = capsys.readouterr().out
    assert "workspace_fork_source_unavailable" in out, out
    assert reason in out, out
    assert [entry["workspace_id"] for entry in load_project_manifest(project)["workspaces"]] == [
        "source"
    ]


def test_without_source_a_fork_still_opens_its_parameters(
    completed_source, scripted_terminal, capsys
):
    project, _source, steps = completed_source
    fork = [
        "workspace",
        "fork",
        "source",
        "branch",
        "--project",
        str(project),
        "--from",
        "placement",
    ]
    assert cli_main.run(fork) == 0
    capsys.readouterr()
    # Two workspaces and none selected: fork source from Synthesis, open its parameters, cancel.
    scripted_terminal([_ENTER, _ENTER, _ENTER, "e", "q"])

    assert cli_main.run(["workspace", "fork", "--project", str(project)]) == 0

    out = capsys.readouterr().out
    assert "workspace id: source-1" in out
    assert "record: param_edit\n  status: cancelled" in out
