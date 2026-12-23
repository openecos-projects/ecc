"""The failure record of a step that did not finish, with its step-log evidence."""

import pytest

from chipcompiler.data.step.failure import FailureKind, step_failure
from chipcompiler.utility.tool_log import LogMark, read_log_lines

LOG = "01_synthesis_yosys/log/synthesis.log"


def _failure(
    tmp_path, *lines: str, kind=FailureKind.TOOL_ERROR, message="worker failed", raw_returncode=None
):
    log = tmp_path / LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    obs = {"raw_returncode": raw_returncode} if raw_returncode is not None else None
    return step_failure(
        kind, message, log_file=log, workspace_dir=tmp_path, resource_observation=obs
    )


def test_the_reason_is_the_first_of_the_last_errors(tmp_path):
    assert _failure(
        tmp_path,
        "-- Running command `abc -liberty cells.lib' --",
        "ERROR: ABC: execution of command failed: return code 134.",
        "ERROR: TCL interpreter returned an error: Yosys command produced an error",
    ) == {
        "kind": "tool_error",
        "summary": "ERROR: ABC: execution of command failed: return code 134.",
        "message": "worker failed",
        "log": LOG,
        "evidence": [
            {
                "line": 2,
                "level": "error",
                "text": "ERROR: ABC: execution of command failed: return code 134.",
            },
            {
                "line": 3,
                "level": "error",
                "text": "ERROR: TCL interpreter returned an error: Yosys command produced an error",
            },
        ],
    }


def test_the_first_and_the_last_errors_are_kept(tmp_path):
    failure = _failure(
        tmp_path,
        "ERROR: cannot open tech.lef",
        "Error: follow-up a",
        "Error: follow-up b",
        "Error: follow-up b",
        "\x1b[1;31mError: follow-up c\x1b[0m",
        "ERROR: stopped",
    )

    assert failure["summary"] == "ERROR: cannot open tech.lef"
    assert failure.get("evidence") == [
        {"line": 1, "level": "error", "text": "ERROR: cannot open tech.lef"},
        {"line": 5, "level": "error", "text": "Error: follow-up c"},
        {"line": 6, "level": "error", "text": "ERROR: stopped"},
    ]


def test_an_error_the_tool_went_on_after_is_not_the_reason(tmp_path):
    failure = _failure(tmp_path, "[ERROR DPL-0036] failed", *["working"] * 100, "done")

    assert failure["summary"] == "worker failed"
    assert [entry["line"] for entry in failure.get("evidence", [])] == [1, 100, 101, 102]


def test_an_early_error_does_not_replace_the_one_the_tool_stopped_on(tmp_path):
    failure = _failure(tmp_path, "Error: recovered", *["working"] * 100, "ERROR: final")

    assert failure["summary"] == "ERROR: final"


def test_a_message_the_log_repeats_is_not_the_reason(tmp_path):
    """Lines of a real Sizer run that succeeded, which printed 3448 of them."""
    noise = [f"Error: pin u{n}_BUFX24_9TLVT_Y/B has no spef" for n in range(200)]

    stopped = _failure(tmp_path, *noise, "ERROR: cannot write the def", *noise[:5])
    only_noise = _failure(tmp_path, *noise)

    assert stopped["summary"] == "ERROR: cannot write the def"
    assert only_noise["summary"] == f"worker failed Possible reason: {noise[0]}"


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        (FailureKind.OUTPUTS_MISSING, "x did not produce the required outputs."),
        (FailureKind.ENGINE_ERROR, "x worker result has a mismatched attempt id."),
        (FailureKind.TOOL_CRASH, "x worker exited with code -9."),
    ],
)
def test_an_uncertain_reason_is_called_possible(tmp_path, kind, message):
    raw_rc = -9 if "code -9" in message else None
    failure = _failure(
        tmp_path,
        "[ERROR DPL-0036] failed",
        "done",
        kind=kind,
        message=message,
        raw_returncode=raw_rc,
    )

    assert failure["summary"] == f"{message} Possible reason: [ERROR DPL-0036] failed"


def test_an_error_of_an_earlier_attempt_is_not_the_reason(tmp_path):
    log = tmp_path / LOG
    _failure(tmp_path, "ERROR: the attempt before")
    mark = LogMark.take(log)

    def again():
        return step_failure(
            FailureKind.TOOL_CRASH,
            "worker exited with code -11.",
            log_file=log,
            workspace_dir=tmp_path,
            log_since=mark,
        )

    assert again()["summary"] == "worker exited with code -11."
    assert "evidence" not in again()
    with open(log, "a", encoding="utf-8") as handle:
        handle.write("ERROR: this attempt\n")
    assert again().get("evidence") == [{"line": 2, "level": "error", "text": "ERROR: this attempt"}]


@pytest.mark.parametrize("text", ["ERROR: new\n", "ERROR: a much longer log than before\n" * 3])
def test_a_log_the_tool_overwrote_is_read_whole(tmp_path, text):
    log = tmp_path / LOG
    _failure(tmp_path, "ERROR: the attempt before")
    mark = LogMark.take(log)
    log.write_text(text, encoding="utf-8")

    assert read_log_lines(log, mark) == text.splitlines()


def test_a_crash_keeps_the_warnings_before_it(tmp_path):
    failure = _failure(
        tmp_path,
        "[WARNING STA-0450] virtual clock clk_v has no sources.",
        "[WARNING STA-1140] library a already exists.",
        "[WARNING STA-1140] library b already exists.",
        "Read 0 / 489 Instances",
        "Sizer failed for step preplace: signal=SIGSEGV(11)",
    )

    assert failure == {
        "kind": "tool_crash",
        "summary": "Sizer failed for step preplace: signal=SIGSEGV(11)",
        "message": "worker failed",
        "log": LOG,
        "evidence": [
            {
                "line": 1,
                "level": "warning",
                "text": "[WARNING STA-0450] virtual clock clk_v has no sources.",
            },
            {"line": 3, "level": "warning", "text": "[WARNING STA-1140] library b already exists."},
            {
                "line": 5,
                "level": "crash",
                "text": "Sizer failed for step preplace: signal=SIGSEGV(11)",
            },
        ],
    }


def test_a_log_without_errors_shows_its_last_lines(tmp_path):
    failure = _failure(tmp_path, "first", "", "loading", "[WARNING] slow", "iteration 600")

    assert failure == {
        "kind": "tool_error",
        "summary": "worker failed",
        "message": "worker failed",
        "log": LOG,
        "evidence": [
            {"line": 3, "level": "context", "text": "loading"},
            {"line": 4, "level": "warning", "text": "[WARNING] slow"},
            {"line": 5, "level": "context", "text": "iteration 600"},
        ],
    }


def test_a_cancelled_step_is_not_explained_by_its_log(tmp_path):
    failure = _failure(tmp_path, "ERROR: x", kind=FailureKind.CANCELLED, message="cancelled")

    assert failure == {"kind": "cancelled", "summary": "cancelled", "message": "cancelled"}


def test_a_missing_log_leaves_the_message(tmp_path):
    failure = step_failure(
        FailureKind.ENGINE_ERROR, "no log", log_file=tmp_path / "x.log", workspace_dir=tmp_path
    )

    assert failure == {"kind": "engine_error", "summary": "no log", "message": "no log"}


def test_long_lines_are_clipped(tmp_path):
    failure = _failure(tmp_path, "ERROR: " + "x" * 400)

    assert len(failure["summary"]) == 300
    assert failure["summary"].endswith("...")
