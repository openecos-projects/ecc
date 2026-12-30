import io
import os
import sys
import threading
import time

import pytest

import chipcompiler.cli.rendering.progress as progress
from chipcompiler.cli.core.types import OutputMode
from chipcompiler.cli.rendering.pretty import BOLD, CYAN, DIM, GREEN, RED, RESET
from chipcompiler.cli.rendering.progress import (
    RunProgressRenderer,
    latest_log_line,
    sanitize_log_line,
    should_enable_run_progress,
    style,
    supports_color,
    truncate_to_width,
)
from chipcompiler.utility.log import redirect_stdio_to_file
from chipcompiler.utility.tool_log import LogMark
from test.cli.rendering.progress_helpers import (
    FakeTTYStderr,
    RecordingRenderer,
    _make_ctx,
    _wait_until,
)

# -- supports_color --


class TestSupportsColor:
    def test_enabled_text_tty(self):
        env = {"TERM": "xterm-256color"}
        assert supports_color(FakeTTYStderr(isatty_value=True), OutputMode.TEXT, env) is True

    def test_disabled_non_tty(self):
        assert supports_color(FakeTTYStderr(isatty_value=False), OutputMode.TEXT) is False

    def test_disabled_no_isattr(self):
        assert supports_color(io.StringIO(), OutputMode.TEXT) is False

    def test_disabled_no_color(self):
        env = {"NO_COLOR": "1"}
        assert supports_color(FakeTTYStderr(isatty_value=True), OutputMode.TEXT, env) is False

    def test_disabled_term_dumb(self):
        env = {"TERM": "dumb"}
        assert supports_color(FakeTTYStderr(isatty_value=True), OutputMode.TEXT, env) is False

    def test_enabled_with_clean_env(self):
        env = {"TERM": "xterm-256color"}
        assert supports_color(FakeTTYStderr(isatty_value=True), OutputMode.TEXT, env) is True


# -- style --


class TestStyle:
    def test_applies_code_when_enabled(self):
        result = style("hello", GREEN, enabled=True)
        assert result == f"{GREEN}hello{RESET}"

    def test_passthrough_when_disabled(self):
        assert style("hello", GREEN, enabled=False) == "hello"


# -- should_enable_run_progress --


class TestShouldEnableRunProgress:
    def test_enabled_text_tty(self):
        ctx = _make_ctx(OutputMode.TEXT)
        assert should_enable_run_progress(ctx, FakeTTYStderr(isatty_value=True)) is True

    def test_disabled_plain(self):
        ctx = _make_ctx(OutputMode.PLAIN)
        assert should_enable_run_progress(ctx, FakeTTYStderr(isatty_value=True)) is False

    def test_disabled_no_tty(self):
        ctx = _make_ctx(OutputMode.TEXT)
        assert should_enable_run_progress(ctx, FakeTTYStderr(isatty_value=False)) is False

    def test_disabled_no_isattr(self):
        ctx = _make_ctx(OutputMode.TEXT)
        assert should_enable_run_progress(ctx, io.StringIO()) is False


# -- sanitize_log_line --


class TestSanitizeLogLine:
    def test_strips_ansi(self):
        assert sanitize_log_line("\x1b[32mOK\x1b[0m") == "OK"

    def test_replaces_control_chars(self):
        assert sanitize_log_line("a\r\nb\tc") == "a b c"

    def test_collapses_spaces(self):
        assert sanitize_log_line("a    b") == "a b"

    def test_strips_whitespace(self):
        assert sanitize_log_line("  hello  ") == "hello"

    def test_empty_string(self):
        assert sanitize_log_line("") == ""

    def test_preserves_normal_text(self):
        assert sanitize_log_line("Synthesis completed") == "Synthesis completed"


# -- truncate_to_width --


class TestTruncateToWidth:
    def test_short_text_passes(self):
        assert truncate_to_width("hi", 80) == "hi"

    def test_long_text_truncated(self):
        text = "x" * 100
        result = truncate_to_width(text, 20)
        assert len(result) == 20
        assert result.endswith("...")

    def test_exact_width(self):
        text = "x" * 10
        assert truncate_to_width(text, 10) == text

    def test_zero_width(self):
        assert truncate_to_width("hello", 0) == ""

    def test_small_width(self):
        assert truncate_to_width("hello", 2) == "he"


# -- latest_log_line --


class TestLatestLogLine:
    def test_returns_last_nonempty_line(self, tmp_path):
        log = tmp_path / "test.log"
        log.write_text("line one\nline two\n\n")
        assert latest_log_line(str(log)) == "line two"

    def test_returns_none_for_missing_file(self):
        assert latest_log_line("/nonexistent/file.log") is None

    def test_returns_none_for_empty_file(self, tmp_path):
        log = tmp_path / "empty.log"
        log.write_text("")
        assert latest_log_line(str(log)) is None

    def test_returns_none_for_none_path(self):
        assert latest_log_line(None) is None

    def test_sanitizes_ansi_in_line(self, tmp_path):
        log = tmp_path / "ansi.log"
        log.write_text("\x1b[32mprogress\x1b[0m\n")
        assert latest_log_line(str(log)) == "progress"

    def test_trailing_newlines_only(self, tmp_path):
        log = tmp_path / "nl.log"
        log.write_text("\n\n\n")
        assert latest_log_line(str(log)) is None


# -- incremental log tail --


class TestIncrementalLogTail:
    def test_timestamp_change_before_append_does_not_replay_previous_attempt(self, tmp_path):
        log = tmp_path / "sta.log"
        log.write_text("old result\n")
        mark = LogMark.take(log)
        assert mark is not None
        tail = progress._IncrementalLogTail(log, "sta", since=mark)
        os.utime(log, ns=(mark.mtime_ns, mark.mtime_ns + 1_000_000_000))
        assert tail.poll() == "running sta, waiting for step log 0s..."
        with log.open("a") as stream:
            stream.write("new result\n")
        assert tail.poll() == "new result"

    def test_first_poll_includes_immediate_output_but_not_the_previous_attempt(self, tmp_path):
        log = tmp_path / "sta.log"
        log.write_text("old result without a newline")
        mark = LogMark.take(log)
        with log.open("a") as stream:
            stream.write("new result\n")
        tail = progress._IncrementalLogTail(log, "sta", since=mark)
        assert tail.poll() == "new result"

    def test_first_poll_detects_overwrite_beyond_previous_end(self, tmp_path):
        log = tmp_path / "sta.log"
        log.write_text("old\n")
        tail = progress._IncrementalLogTail(log, "sta", since=LogMark.take(log))
        log.write_text("new longer result\n")
        assert tail.poll() == "new longer result"

    def test_reads_only_appended_complete_lines(self, tmp_path):
        log = tmp_path / "step.log"
        log.write_text("first\n")
        tail = progress._IncrementalLogTail(str(log), "floorplan", stale_after=10.0)

        assert tail.poll(now=0.0) == "first"

        log.write_text("first\nsecond\n")

        assert tail.poll(now=1.0) == "second"

    def test_carries_partial_line_until_newline_arrives(self, tmp_path):
        log = tmp_path / "step.log"
        log.write_text("partial")
        tail = progress._IncrementalLogTail(str(log), "floorplan", stale_after=10.0)

        assert tail.poll(now=0.0) == "running floorplan, waiting for step log 0s..."

        log.write_text("partial line\n")

        assert tail.poll(now=1.0) == "partial line"

    def test_ignores_empty_or_pure_control_lines(self, tmp_path):
        log = tmp_path / "step.log"
        log.write_text("\x1b[31m\x1b[0m\n\nreal\n")
        tail = progress._IncrementalLogTail(str(log), "floorplan", stale_after=10.0)

        assert tail.poll(now=0.0) == "real"

    def test_restarts_when_file_is_truncated(self, tmp_path):
        log = tmp_path / "step.log"
        log.write_text("old\n")
        tail = progress._IncrementalLogTail(str(log), "floorplan", stale_after=10.0)
        assert tail.poll(now=0.0) == "old"

        log.write_text("new\n")

        assert tail.poll(now=1.0) == "new"

    def test_restarts_when_replaced_file_grows_beyond_previous_offset(self, tmp_path):
        log = tmp_path / "step.log"
        log.write_text("old\n")
        tail = progress._IncrementalLogTail(str(log), "floorplan", stale_after=10.0)
        assert tail.poll(now=0.0) == "old"

        log.write_text("replacement line\n")

        assert tail.poll(now=1.0) == "replacement line"

    def test_reports_stale_status_without_losing_last_line(self, tmp_path):
        log = tmp_path / "step.log"
        log.write_text("StaDataPropagation.cc:710] data bwd propagation start\n")
        tail = progress._IncrementalLogTail(str(log), "floorplan", stale_after=5.0)
        assert tail.poll(now=10.0) == "StaDataPropagation.cc:710] data bwd propagation start"

        assert (
            tail.poll(now=16.0) == "running floorplan, last log 6s ago: "
            "StaDataPropagation.cc:710] data bwd propagation start"
        )
        assert tail.last_line == "StaDataPropagation.cc:710] data bwd propagation start"


class TestMonitorLogProgress:
    def test_late_created_log_updates_after_initial_waiting_status(self, tmp_path):
        log = tmp_path / "late.log"
        renderer = RecordingRenderer()
        stop_event = threading.Event()
        monitor = threading.Thread(
            target=progress._monitor_log_progress,
            args=(renderer, str(log), "floorplan", stop_event),
            kwargs={"interval": 0.01, "stale_after": 10.0},
            daemon=True,
        )

        monitor.start()
        try:
            assert _wait_until(
                lambda: renderer.has_line_containing("waiting for step log"), timeout=1.0
            )
            log.write_text("first appended line\n")
            assert _wait_until(
                lambda: renderer.has_line_containing("first appended line"), timeout=1.0
            )
        finally:
            stop_event.set()
            monitor.join(timeout=1.0)

    def test_silent_log_switches_from_banner_to_stale_status(self, tmp_path):
        log = tmp_path / "silent.log"
        log.write_text("|_| |_/_/\\_\\ |_|\n")
        renderer = RecordingRenderer()
        stop_event = threading.Event()
        monitor = threading.Thread(
            target=progress._monitor_log_progress,
            args=(renderer, str(log), "floorplan", stop_event),
            kwargs={"interval": 0.01, "stale_after": 0.03},
            daemon=True,
        )

        monitor.start()
        try:
            assert _wait_until(lambda: renderer.has_line_containing("|_| |_"), timeout=1.0)
            assert _wait_until(lambda: renderer.has_line_containing("last log"), timeout=1.0)
            assert renderer.has_line_containing("running floorplan")
        finally:
            stop_event.set()
            monitor.join(timeout=1.0)

    def test_isolated_monitor_renders_stale_status_while_main_thread_is_busy(self, tmp_path):
        log = tmp_path / "silent.log"
        output = tmp_path / "progress.txt"
        log.write_text("|_| |_/_/\\_\\ |_|\n")

        with open(output, "w", encoding="utf-8", buffering=1) as stream:
            renderer = RunProgressRenderer(stream, color=False)
            stop_event, monitor = progress._start_log_monitor(
                renderer,
                str(log),
                "floorplan",
                isolated=True,
                interval=0.01,
                stale_after=0.03,
            )
            previous_interval = sys.getswitchinterval()
            try:
                sys.setswitchinterval(0.5)
                deadline = time.time() + 0.15
                while time.time() < deadline:
                    pass
            finally:
                sys.setswitchinterval(previous_interval)
                stop_event.set()
                monitor.join(timeout=1.0)

        assert "running floorplan, last log" in output.read_text()


# -- RunProgressRenderer --


class TestRunProgressRenderer:
    def test_running_writes_log_prefix(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.running("working...")
        output = "".join(buf.written)
        assert output.startswith("\r\x1b[K")
        assert "  log: working..." in output

    def test_clear_noop_without_transient(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.clear()
        assert buf.written == []

    def test_truncates_long_running_text(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 20)
        r.running("x" * 100)
        output = "".join(buf.written)
        display = output.replace("\r\x1b[K", "")
        assert len(display) <= 20

    def test_start_step_emits_header(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.start_step("synthesis", "yosys")
        output = "".join(buf.written)
        assert "> synthesis (yosys)\n" in output

    def test_start_step_separator_after_first(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.start_step("synthesis", "yosys")
        r.start_step("floorplan", "ecc")
        output = "".join(buf.written)
        assert "\n> floorplan (ecc)\n" in output

    def test_start_step_no_separator_before_first(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.start_step("synthesis", "yosys")
        output = "".join(buf.written)
        assert not output.startswith("\n")

    def test_start_run_emits_header(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.start_run("default", "/tmp/runs/default")
        output = "".join(buf.written)
        assert "[run] default workspace=/tmp/runs/default\n" in output

    def test_finish_step_success(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.finish_step(
            "synthesis",
            "yosys",
            "success",
            "0:00:06",
            "output/synth.log",
            "ecc log synthesis --errors",
            success=True,
        )
        output = "".join(buf.written)
        assert "+ synthesis (yosys) 0:00:06\n" in output
        assert "  log: output/synth.log\n" in output
        assert "  inspect: ecc log synthesis --errors\n" in output

    def test_finish_step_non_success(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.finish_step(
            "placement",
            "dreamplace",
            "incomplete",
            "0:00:00",
            "",
            "ecc log placement --errors",
            success=False,
        )
        output = "".join(buf.written)
        assert "x placement (dreamplace) incomplete 0:00:00\n" in output
        assert "  log: \n" in output
        assert "  inspect: ecc log placement --errors\n" in output

    def test_finish_step_skipped_is_distinct_from_success_and_failure(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.finish_step(
            "postroutelec",
            "kepler_formal",
            "skipped",
            "0:00:00",
            "",
            "ecc log postroutelec --errors",
            success=True,
            skipped=True,
        )
        output = "".join(buf.written)
        assert "- postroutelec (kepler_formal) skipped 0:00:00\n" in output
        assert "+ postroutelec" not in output
        assert "x postroutelec" not in output

    def test_finish_step_clears_transient_to_clean_line(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.running("transient log")
        r.finish_step("synthesis", "yosys", "success", "0:00:06", "log", "cmd", success=True)
        output = "".join(buf.written)
        # The final clear before the summary must move to a clean line
        assert "\r\x1b[K\n+ synthesis" in output

    def test_finish_step_non_success_clears_transient_to_clean_line(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80)
        r.running("transient log")
        r.finish_step("placement", "dreamplace", "incomplete", "0:00:00", "", "cmd", success=False)
        output = "".join(buf.written)
        assert "\r\x1b[K\nx placement" in output

    def test_running_with_color(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80, color=True)
        r.running("working...")
        output = "".join(buf.written)
        assert DIM in output
        assert "log:" in output

    def test_running_without_color(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80, color=False)
        r.running("working...")
        output = "".join(buf.written)
        assert DIM not in output

    def test_no_color_codes_when_disabled(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80, color=False)
        r.start_run("default", "/tmp")
        r.start_step("synthesis", "yosys")
        r.finish_step("synthesis", "yosys", "success", "0:00:06", "log", "cmd", success=True)
        output = "".join(buf.written)
        for code in (BOLD, DIM, CYAN, GREEN, RED):
            assert code not in output

    def test_start_step_with_color(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80, color=True)
        r.start_step("synthesis", "yosys")
        output = "".join(buf.written)
        assert CYAN in output
        # Cyan sequence must appear before the `>` marker in raw output
        cyan_pos = output.find(CYAN)
        marker_pos = output.find(">")
        assert cyan_pos < marker_pos

    def test_start_run_with_color(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80, color=True)
        r.start_run("default", "/tmp")
        output = "".join(buf.written)
        assert BOLD in output

    def test_finish_step_success_with_color(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80, color=True)
        r.finish_step("synthesis", "yosys", "success", "0:00:06", "log", "cmd", success=True)
        output = "".join(buf.written)
        assert GREEN in output

    def test_finish_step_non_success_with_color(self):
        buf = FakeTTYStderr(isatty_value=True)
        r = RunProgressRenderer(buf, width_fn=lambda: 80, color=True)
        r.finish_step("placement", "dreamplace", "incomplete", "0:00:00", "", "cmd", success=False)
        output = "".join(buf.written)
        assert RED in output


# -- progress stream / stdio guard helpers --


class TestStableProgressStream:
    def test_fallback_returns_stream_without_fileno(self):
        buf = FakeTTYStderr(isatty_value=True)

        stream = progress._stable_stream_from(buf)

        assert stream is buf

    def test_uses_dup_for_fd_backed_stream(self, capfd):
        stream = progress._stable_stream_from(sys.stderr)
        saved_stderr_fd = os.dup(2)
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull_fd, 2)
            stream.write("stable stderr\n")
            stream.flush()
        finally:
            stream.close()
            os.dup2(saved_stderr_fd, 2)
            os.close(saved_stderr_fd)
            os.close(devnull_fd)

        captured = capfd.readouterr()
        assert "stable stderr" in captured.err

    def test_preserves_fd_stream_error_handler(self, tmp_path):
        path = tmp_path / "stderr.txt"
        with open(path, "w", encoding="ascii", errors="backslashreplace") as original:
            stream = progress._stable_stream_from(original)
            try:
                stream.write("✓\n")
                stream.flush()
            finally:
                stream.close()

        assert "\\u2713" in path.read_text()


class TestPreserveCliStdio:
    def test_restores_fd_stdout_stderr_after_redirect(self, tmp_path, capfd):
        log_file = tmp_path / "step.log"

        with progress.preserve_cli_stdio():
            redirected = redirect_stdio_to_file(str(log_file))
            print("inside stdout")
            sys.stderr.write("inside stderr\n")
            redirected.flush()

        print("after stdout")
        sys.stderr.write("after stderr\n")

        captured = capfd.readouterr()
        assert "after stdout" in captured.out
        assert "after stderr" in captured.err
        assert "after stdout" not in log_file.read_text()
        assert "after stderr" not in log_file.read_text()

    def test_restores_fd_stdout_stderr_after_exception(self, tmp_path, capfd):
        log_file = tmp_path / "step.log"

        with pytest.raises(RuntimeError, match="boom"), progress.preserve_cli_stdio():
            redirect_stdio_to_file(str(log_file))
            raise RuntimeError("boom")

        print("after stdout")
        sys.stderr.write("after stderr\n")

        captured = capfd.readouterr()
        assert "after stdout" in captured.out
        assert "after stderr" in captured.err
        assert "after stdout" not in log_file.read_text()
        assert "after stderr" not in log_file.read_text()
