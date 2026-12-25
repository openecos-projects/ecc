import io
from typing import Any

import pytest

import chipcompiler.cli.rendering.progress as progress
from chipcompiler.cli.inspection.log_view import LineKind, LogLine
from chipcompiler.cli.rendering.progress import (
    RunProgressRenderer,
    format_error_context,
)
from chipcompiler.data import StateEnum
from test.cli.rendering.progress_helpers import (
    SYNTHESIS_FAILURE,
    FakeTTYStderr,
    _make_ctx,
    _make_flow,
    _make_step,
    _make_ws,
    _strip_ansi,
    run_fresh_with_progress,
)

# ---------------------------------------------------------------------------
# Failure context block formatting (AC-5)
# ---------------------------------------------------------------------------


class TestFormatErrorContext:
    def test_first_line_is_error_log_path(self):
        ctx_lines = [LogLine(10, LineKind.ERROR, "Error: something")]
        out = format_error_context("log/synthesis.log", ctx_lines, "ecc log synthesis", color=False)
        assert out.startswith("error: log/synthesis.log")

    def test_includes_numbered_context_lines(self):
        ctx_lines = [
            LogLine(8, LineKind.INFO, "INFO: before"),
            LogLine(9, LineKind.WARNING, "Warning: careful"),
            LogLine(10, LineKind.ERROR, "Error: failed"),
        ]
        out = format_error_context("log/synthesis.log", ctx_lines, "ecc log synthesis", color=False)
        for ll in ctx_lines:
            assert str(ll.line_no) in out
            assert ll.text in out

    def test_compact_kind_labels(self):
        ctx_lines = [
            LogLine(5, LineKind.ERROR, "bad"),
            LogLine(6, LineKind.WARNING, "meh"),
            LogLine(7, LineKind.TRACEBACK, "  File ..."),
            LogLine(8, LineKind.INFO, "ok"),
        ]
        out = format_error_context("log/p.log", ctx_lines, "ecc log step", color=False)
        assert "ERROR" in out
        assert "WARN" in out
        assert "TRACE" in out
        assert "INFO" in out

    def test_footer_includes_for_more_log_info(self):
        ctx_lines = [LogLine(1, LineKind.ERROR, "failed")]
        out = format_error_context(
            "log/p.log", ctx_lines, "ecc log synthesis --project myproj", color=False
        )
        assert "For more log info:" in out
        assert "ecc log synthesis --project myproj" in out

    def test_footer_includes_command_grep_field(self):
        ctx_lines = [LogLine(1, LineKind.ERROR, "failed")]
        log_cmd = "ecc log synthesis --project myproj --run-id abc123"
        out = format_error_context("log/p.log", ctx_lines, log_cmd, color=False)
        assert 'command="ecc log synthesis --project myproj --run-id abc123"' in out

    def test_project_and_run_id_preserved_in_footer(self):
        ctx_lines = [LogLine(1, LineKind.ERROR, "failed")]
        log_cmd = "ecc log synthesis --project /path/to/proj --run-id run42"
        out = format_error_context("log/p.log", ctx_lines, log_cmd, color=False)
        assert "--project /path/to/proj" in out
        assert "--run-id run42" in out

    def test_color_gating_no_ansi_when_disabled(self):
        ctx_lines = [LogLine(10, LineKind.ERROR, "Error: bad")]
        out = format_error_context("log/p.log", ctx_lines, "ecc log step", color=False)
        assert "\x1b[" not in out

    def test_color_gating_ansi_when_enabled(self):
        ctx_lines = [LogLine(10, LineKind.ERROR, "Error: bad")]
        out = format_error_context("log/p.log", ctx_lines, "ecc log step", color=True)
        assert "\x1b[" in out

    def test_line_number_padding_consistent(self):
        ctx_lines = [
            LogLine(1, LineKind.PLAIN, "first"),
            LogLine(10, LineKind.ERROR, "error"),
            LogLine(100, LineKind.PLAIN, "hundred"),
        ]
        out = format_error_context("log/p.log", ctx_lines, "ecc log step", color=False)
        lines = out.strip().split("\n")
        context_lines = [
            line
            for line in lines
            if line.strip()
            and not line.startswith("error:")
            and not line.startswith("For")
            and not line.startswith("command=")
        ]
        for line in context_lines:
            assert line.startswith(" ")

    def test_empty_context(self):
        out = format_error_context("log/p.log", [], "ecc log step", color=False)
        assert "error: log/p.log" in out
        assert "For more log info:" in out


# ---------------------------------------------------------------------------
# Failure context progress integration (AC-6)
# ---------------------------------------------------------------------------


def test_the_failure_block_ends_with_the_hint_of_a_recognized_cause():
    failure = {
        **SYNTHESIS_FAILURE,
        "kind": "input_error",
        "code": "synthesis.rtl_error",
        "hint": "The RTL has an error at gcd.v:24.",
    }

    assert progress.format_failure(failure, color=False) == (
        "  reason: Error: something failed (input_error)\n"
        "    3 ERROR Error: something failed\n"
        "  hint: The RTL has an error at gcd.v:24. (synthesis.rtl_error)\n"
    )


class TestFailureContextIntegration:
    @pytest.fixture(autouse=True)
    def _disable_snapshot_sink(self, monkeypatch):
        monkeypatch.setattr(progress, "event_sink_for_workspace", lambda workspace: None)

    def _failing_flow(self, tmp_path):
        log_file = tmp_path / "synth.log"
        log_file.write_text("Error: previous attempt\n")

        def fail(_flow, _step):
            with log_file.open("a") as stream:
                stream.write("line 2\nError: something failed\nline 4\n")
            return StateEnum.Imcomplete

        workspace: Any = _make_ws(str(tmp_path))
        workspace.flow.data["steps"] = [
            {"name": "synthesis", "tool": "yosys", "failure": SYNTHESIS_FAILURE}
        ]
        return _make_flow(
            workspace,
            [_make_step("synthesis", "yosys", str(log_file))],
            fail,
        )

    def test_failed_step_prints_why_it_failed(self, tmp_path):
        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(self._failing_flow(tmp_path), _make_ctx(), "myproj", buf)
        assert result is False
        plain = _strip_ansi("".join(buf.written))
        assert (
            "x synthesis (yosys) incomplete 0:00:00\n"
            "  log: synth.log\n"
            "  inspect: ecc log synthesis --project myproj\n"
            "  reason: Error: something failed (tool_error)\n"
            "    3 ERROR Error: something failed\n"
        ) in plain
        assert "For more log info:" not in plain

    def test_verbose_also_prints_the_log_around_the_error(self, tmp_path):
        buf = FakeTTYStderr(isatty_value=True)
        ctx = _make_ctx(verbose=True)
        assert run_fresh_with_progress(self._failing_flow(tmp_path), ctx, "myproj", buf) is False
        plain = _strip_ansi("".join(buf.written))
        assert "reason: Error: something failed (tool_error)" in plain
        assert "error: synth.log" in plain
        assert "previous attempt" not in plain
        assert "line 4" in plain
        assert "For more log info:" in plain

    def test_verbose_gate_block_shows_reason_without_previous_attempt_log(self, tmp_path):
        log_file = tmp_path / "floorplan.log"
        log_file.write_text("Error: previous attempt\n")
        step = _make_step("floorplan", "ecc", log_file)
        workspace: Any = _make_ws(str(tmp_path))
        failure = {"kind": "gate_blocked", "summary": "Synthesis checklist blocked floorplan"}
        workspace.flow.data["steps"] = [{"name": "floorplan", "tool": "ecc", "failure": failure}]
        stream = io.StringIO()
        sink = progress.RunProgressEventSink(
            RunProgressRenderer(stream), workspace, project=None, run_id=None, verbose=True
        )

        sink.on_step_completed(step, StateEnum.Invalid)

        output = stream.getvalue()
        assert "reason: Synthesis checklist blocked floorplan (gate_blocked)" in output
        assert "previous attempt" not in output

    def test_successful_step_no_context_block(self, tmp_path):
        log_file = tmp_path / "synth.log"
        log_file.write_text("line 1\nline 2\nall good\n")

        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys", str(log_file))],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), "myproj", buf)
        assert result is True
        plain = _strip_ansi("".join(buf.written))
        assert "error:" not in plain
        assert "For more log info:" not in plain

    def test_missing_log_no_context_block(self, tmp_path):
        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys", "/nonexistent/synth.log")],
            lambda self, s: StateEnum.Imcomplete,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), "myproj", buf)
        assert result is False
        plain = _strip_ansi("".join(buf.written))
        assert "error:" not in plain
        assert "For more log info:" not in plain
        assert "log:" in plain
        assert "inspect:" in plain

    def test_empty_log_no_context_block(self, tmp_path):
        log_file = tmp_path / "empty.log"
        log_file.write_text("")

        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys", str(log_file))],
            lambda self, s: StateEnum.Imcomplete,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), "myproj", buf)
        assert result is False
        plain = _strip_ansi("".join(buf.written))
        assert "For more log info:" not in plain

    def test_existing_log_and_inspect_lines_remain(self, tmp_path):
        log_file = tmp_path / "synth.log"
        log_file.write_text("line 1\nError: fail\nline 3\n")

        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys", str(log_file))],
            lambda self, s: StateEnum.Imcomplete,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), "myproj", buf)
        assert result is False
        plain = _strip_ansi("".join(buf.written))
        assert "log:" in plain
        assert "inspect:" in plain

    def test_context_block_no_blank_lines_between_rows(self, tmp_path):
        log_file = tmp_path / "synth.log"

        def fail(_flow, _step):
            log_file.write_text("line one\nline two\nError: boom\nline four\n")
            return StateEnum.Imcomplete

        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys", str(log_file))],
            fail,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(verbose=True), "myproj", buf)
        assert result is False
        raw = "".join(buf.written)

        header_pos = raw.find("error:")
        footer_pos = raw.find("For more log info:", header_pos)
        assert header_pos >= 0
        assert footer_pos > header_pos

        block = raw[header_pos:footer_pos]
        plain_block = _strip_ansi(block)
        all_lines = plain_block.rstrip("\n").split("\n")

        body_lines = [line for line in all_lines if not line.startswith("error:")]
        assert len(body_lines) > 0

        for i, line in enumerate(body_lines):
            assert line.strip() != "", f"blank line at index {i} in context block: {body_lines!r}"
            assert line.startswith(" "), f"context row not indented at index {i}: {line!r}"
