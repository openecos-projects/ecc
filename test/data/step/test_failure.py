"""The failure record of a step that did not finish, with its step-log evidence."""

from chipcompiler.data.step.failure import FailureKind, step_failure

LOG = "01_synthesis_yosys/log/synthesis.log"


def _failure(tmp_path, *lines: str, kind=FailureKind.TOOL_ERROR, message="worker failed"):
    log = tmp_path / LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return step_failure(kind, message, log_file=log, workspace_dir=tmp_path)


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


def test_only_the_last_distinct_errors_are_kept(tmp_path):
    failure = _failure(
        tmp_path,
        "Error: early and unrelated",
        "Error: pin a",
        "Error: pin a",
        "\x1b[1;31mError: pin b\x1b[0m",
        "ERROR: final",
    )

    assert failure["summary"] == "Error: pin a"
    assert failure.get("evidence") == [
        {"line": 3, "level": "error", "text": "Error: pin a"},
        {"line": 4, "level": "error", "text": "Error: pin b"},
        {"line": 5, "level": "error", "text": "ERROR: final"},
    ]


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
    assert failure["summary"].endswith("…")
