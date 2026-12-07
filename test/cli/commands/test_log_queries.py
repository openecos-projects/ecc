"""`ecc log STEP --errors` and `ecc log --events`: the parts of a run's logs asked for."""

import json
import os

import pytest

from chipcompiler.cli import main as cli_main

RUN_ID = "9f854bfc-7154-4701-ac23-c36a69397b16"
EVENTS = [
    {"seq": 1, "event": "run.started", "level": "info", "message": "run started, 2 steps"},
    {
        "seq": 2,
        "event": "step.finished",
        "level": "info",
        "step": "synthesis",
        "tool": "yosys",
        "message": "synthesis (yosys) success in 0:0:8",
        "data": {"status": "success"},
    },
    {
        "seq": 3,
        "event": "step.finished",
        "level": "error",
        "step": "floorplan",
        "tool": "ecc",
        "message": "floorplan (ecc) failed (tool_error): Error: no rows",
        "data": {"status": "incomplete", "failure": {"kind": "tool_error"}},
    },
    {"seq": 4, "event": "run.finished", "level": "error", "message": "run failed at floorplan"},
]


@pytest.fixture
def workspace(create_cli_project, create_flow_json):
    project = create_cli_project()
    run_dir = os.path.join(project, "default")
    create_flow_json(run_dir, profile="main")
    log_dir = os.path.join(run_dir, "synthesis_yosys", "log")
    os.makedirs(log_dir)
    with open(os.path.join(log_dir, "synthesis.log"), "w") as handle:
        handle.write(
            "reading gcd.v\n"
            '    "error": null,\n'
            "Warning: Replacing memory \\mem with list of registers.\n"
            "ERROR: Module `gdc' not found!\n"
            "done\n"
        )
    os.makedirs(os.path.join(run_dir, "log"))
    with open(os.path.join(run_dir, "log", f"{RUN_ID}.events.jsonl"), "w") as handle:
        handle.writelines(json.dumps(event) + "\n" for event in EVENTS)
    return project


def _log(project, *args):
    return cli_main.run(["log", *args, "--project", project])


def test_errors_keeps_the_error_and_warning_lines_with_their_numbers(
    workspace, capsys, plain_records
):
    assert _log(workspace, "synthesis", "--errors", "--plain") == 0

    records = plain_records(capsys.readouterr().out)
    assert [(r["line_no"], r["kind"], r["line"]) for r in records] == [
        ("3", "warning", "Warning: Replacing memory \\mem with list of registers."),
        ("4", "error", "ERROR: Module `gdc' not found!"),
    ]


def test_errors_limit_keeps_the_last_lines(workspace, capsys, plain_records):
    assert _log(workspace, "synthesis", "--errors", "--limit", "1", "--plain") == 0

    assert [r["line_no"] for r in plain_records(capsys.readouterr().out)] == ["4"]


def test_errors_text_shows_line_numbers(workspace, capsys):
    assert _log(workspace, "synthesis", "--errors") == 0

    out = capsys.readouterr().out
    assert "  3 warn  Warning: Replacing memory" in out
    assert "  4 error ERROR: Module `gdc' not found!" in out
    assert "reading gcd.v" not in out


def test_events_of_the_latest_run(workspace, capsys):
    assert _log(workspace, "--events", "--json") == 0

    records = json.loads(capsys.readouterr().out)
    source = f"log/{RUN_ID}.events.jsonl"
    assert records == [{"source": source, **event} for event in EVENTS]


@pytest.mark.parametrize(
    ("args", "seqs"),
    [
        (["--level", "error"], ["3", "4"]),
        (["--type", "step.finished"], ["2", "3"]),
        (["floorplan"], ["3"]),
        (["--limit", "1"], ["4"]),
        (["--type", "step.finished,run.finished", "--level", "warning"], ["3", "4"]),
    ],
)
def test_events_filters(workspace, capsys, plain_records, args, seqs):
    assert _log(workspace, *args, "--events", "--plain") == 0

    records = plain_records(capsys.readouterr().out)
    assert [r["seq"] for r in records] == seqs
    assert all("data" not in r for r in records)


def test_events_of_an_unknown_run(workspace, capsys, plain_records):
    assert _log(workspace, "--events", "--run-id", "nope", "--plain") == 1

    assert plain_records(capsys.readouterr().out)[0]["error"] == "run_not_found"


@pytest.mark.parametrize(
    "args",
    [
        ["--errors"],
        ["synthesis", "--errors", "--events"],
        ["--type", "step.finished"],
        ["--events", "--level", "fatal"],
    ],
)
def test_misused_options_are_usage_errors(workspace, capsys, args):
    assert _log(workspace, *args) == 2
