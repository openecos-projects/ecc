"""`ecc log STEP --errors` of a failed step starts with the reason ECC recorded."""

import json
import os

import pytest

from chipcompiler.cli import main as cli_main

# A worker exception: the tool never wrote it to the step log.
FAILURE = {
    "kind": "tool_error",
    "summary": "rcx(ecc) worker reported failure: RuntimeError: type must be string, but is null",
    "message": "rcx(ecc) worker reported failure: RuntimeError: type must be string, but is null",
    "log": "rcx_ecc/log/rcx.log",
    "evidence": [{"line": 2, "level": "warning", "text": "Warning: thread_num is 64, using 3."}],
}
REASON = {
    "step": "rcx",
    "failure_kind": "tool_error",
    "reason": FAILURE["summary"],
    "reason_log": "rcx_ecc/log/rcx.log",
}


@pytest.fixture
def project(create_cli_project, create_flow_json):
    project = create_cli_project()
    run_dir = os.path.join(project, "default")
    create_flow_json(
        run_dir, steps=[{"name": "rcx", "tool": "ecc", "state": "Incomplete", "failure": FAILURE}]
    )
    os.makedirs(os.path.join(run_dir, "rcx_ecc", "log"))
    return project


def _write_log(project, text):
    with open(os.path.join(project, "default", "rcx_ecc", "log", "rcx.log"), "w") as handle:
        handle.write(text)


def _errors(project, *args):
    return cli_main.run(["log", "rcx", "--errors", *args, "--project", project])


def test_the_recorded_reason_comes_before_the_lines_of_the_log(project, capsys, plain_records):
    _write_log(project, "Starting...\nWarning: thread_num is 64, using 3.\n")

    assert _errors(project, "--plain") == 0

    reason, line = plain_records(capsys.readouterr().out)
    assert {key: reason[key] for key in REASON} == REASON
    assert "line_no" not in reason
    assert (line["line_no"], line["kind"], line["line"]) == (
        "2",
        "warning",
        "Warning: thread_num is 64, using 3.",
    )


def test_a_failed_step_whose_log_has_no_error_line_still_gets_its_reason(
    project, capsys, plain_records
):
    _write_log(project, "Starting...\n")

    assert _errors(project, "--plain") == 0

    (record,) = plain_records(capsys.readouterr().out)
    assert record["reason"] == FAILURE["summary"]
    assert "log_status" not in record


def test_limit_counts_the_lines_of_the_log_only(project, capsys, plain_records):
    _write_log(project, "Warning: one\nWarning: two\n")

    assert _errors(project, "--limit", "1", "--plain") == 0

    reason, line = plain_records(capsys.readouterr().out)
    assert (reason["failure_kind"], line["line"]) == ("tool_error", "Warning: two")


def test_text_shows_the_reason_above_the_numbered_lines(project, capsys):
    _write_log(project, "Starting...\nWarning: thread_num is 64, using 3.\n")

    assert _errors(project) == 0

    out = capsys.readouterr().out
    assert out.index(f"reason: {FAILURE['summary']}") < out.index("2 warn  Warning: thread_num")
    assert "at: rcx_ecc/log/rcx.log" in out
    assert "inspect: ecc log rcx" in out


def test_json_carries_the_whole_failure_record(project, capsys):
    _write_log(project, "Starting...\nWarning: thread_num is 64, using 3.\n")

    assert _errors(project, "--json") == 0

    reason, line = json.loads(capsys.readouterr().out)
    assert reason["failure"] == FAILURE
    assert line["line_no"] == 2
