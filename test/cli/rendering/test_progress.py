import copy
import io
import os
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import chipcompiler.cli.rendering.progress as progress
from chipcompiler.cli.core.types import CommandContext, OutputMode
from chipcompiler.cli.inspection.log_view import LineKind, LogLine
from chipcompiler.cli.rendering.pretty import BOLD, CYAN, DIM, GREEN, RED, RESET
from chipcompiler.cli.rendering.progress import (
    RunProgressRenderer,
    format_error_context,
    latest_log_line,
    run_progress_event_sink,
    run_with_step_progress,
    sanitize_log_line,
    should_enable_run_progress,
    style,
    supports_color,
    truncate_to_width,
)
from chipcompiler.data import LogPaths, StateEnum
from chipcompiler.engine import ExecutionPlan, execute
from chipcompiler.utility.log import redirect_stdio_to_file
from chipcompiler.utility.tool_log import LogMark

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def _strip_ansi(text):
    return _ANSI_RE.sub("", text)


class FakeTTYStderr:
    def __init__(self, *, isatty_value=True):
        self._isatty = isatty_value
        self.written = []

    def isatty(self):
        return self._isatty

    def write(self, s):
        self.written.append(s)

    def flush(self):
        pass


class RecordingEventSink:
    def __init__(self):
        self.calls = []
        self.execution = {"schema_version": 1, "run_id": "test1"}
        self.runtime_operation = None

    def on_execution_started(self, intent, step_ids):
        self.calls.append(("execution_started", intent, step_ids))

    def on_step_started(self, step):
        self.calls.append(("step_started", step.name))

    def on_step_completed(self, step, state, error=None):
        self.calls.append(("step_completed", step.name, state.value, error))

    def on_execution_finished(self, state, error):
        self.calls.append(("execution_finished", state, error))

    def raise_if_cancelled(self):
        self.calls.append(("raise_if_cancelled",))


class RecordingRenderer:
    def __init__(self):
        self.lines = []
        self._lock = threading.Lock()

    def running(self, text):
        with self._lock:
            self.lines.append(text)

    def has_line_containing(self, needle):
        with self._lock:
            return any(needle in line for line in self.lines)


def _wait_until(predicate, timeout=1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _make_ctx(mode=OutputMode.TEXT, run_id=None, *, verbose=False):
    return CommandContext(
        project_dir="/tmp/project",
        project=None,
        run_dir="/tmp/project/runs/default",
        run_id=run_id,
        output_mode=mode,
        verbose=verbose,
    )


SYNTHESIS_FAILURE = {
    "kind": "tool_error",
    "summary": "Error: something failed",
    "message": "synthesis(yosys) worker reported failure",
    "log": "synth.log",
    "evidence": [{"line": 3, "level": "error", "text": "Error: something failed"}],
}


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


# -- fresh run progress (engine execution under the progress sink) --


def _make_ws(directory="/tmp"):
    return type(
        "WS",
        (),
        {
            "home": type("Home", (), {"reset": lambda self: None})(),
            "logger": type(
                "L",
                (),
                {
                    "info": lambda *a, **k: None,
                    "warning": lambda *a, **k: None,
                    "log_section": lambda self, msg: None,
                    "log_separator": lambda *a, **k: None,
                },
            )(),
            "flow": type("F", (), {"data": {"schema_version": 3, "steps": []}, "path": ""})(),
            "directory": directory,
        },
    )()


def _make_step(name, tool, log_file=""):
    log = LogPaths(file=Path(log_file)) if log_file else LogPaths()
    return type("WSS", (), {"name": name, "tool": tool, "log": log})()


def _make_flow(ws, steps, run_step_fn):
    """A flow whose ``run_steps`` reports steps to the observer like EngineFlow."""

    def run_steps(self, *, rerun=False, observer: Any = None, require_full_ledger=True):
        for step in steps:
            observer.on_step_started(step)
            state = run_step_fn(self, step)
            observer.on_step_completed(step, state)
            if state != StateEnum.Success:
                return False
        return True

    return type(
        "EF",
        (),
        {
            "workspace": ws,
            "workspace_steps": steps,
            "run_steps": run_steps,
        },
    )()


def run_fresh_with_progress(flow, ctx, project, stderr):
    """The terminal path of a fresh ``ecc run``: engine execution under the sink."""
    with (
        progress.preserve_cli_stdio(),
        run_progress_event_sink(flow, ctx, project, stderr) as sink,
    ):
        return execute(flow, ExecutionPlan(intent="run"), event_sink=sink).succeeded


class TestFreshRunProgress:
    @pytest.fixture(autouse=True)
    def _disable_snapshot_sink(self, monkeypatch):
        monkeypatch.setattr(progress, "event_sink_for_workspace", lambda workspace: None)

    def test_success_summary_format(self, tmp_path):
        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys", str(tmp_path / "synth.log"))],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), None, buf)
        assert result is True
        output = "".join(buf.written)
        assert "+ synthesis (yosys)" in output
        assert "status=success" not in output

    def test_summary_includes_inspect_detail_line(self):
        flow = _make_flow(
            _make_ws(),
            [_make_step("synthesis", "yosys", "/tmp/synth.log")],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        run_fresh_with_progress(flow, _make_ctx(), "myproject", buf)
        plain = _strip_ansi("".join(buf.written))
        assert "  inspect: ecc log synthesis --project myproject\n" in plain

    def test_summary_includes_log_detail_line(self, tmp_path):
        log_file = tmp_path / "synth.log"
        log_file.write_text("content\n")

        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys", str(log_file))],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        run_fresh_with_progress(flow, _make_ctx(), None, buf)
        output = "".join(buf.written)
        assert "  log:" in output

    def test_run_label_uses_ctx_run_id(self, tmp_path):
        run_dir = tmp_path / "sweeps" / "s1" / "r4"
        flow = _make_flow(
            _make_ws(str(run_dir)),
            [_make_step("synthesis", "yosys", str(tmp_path / "synth.log"))],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(run_id="sweeps/s1/r4"), None, buf)

        assert result is True
        plain = _strip_ansi("".join(buf.written))
        assert f"[run] sweeps/s1/r4 workspace={run_dir}\n" in plain

    def test_inspect_detail_carries_run_id(self):
        flow = _make_flow(
            _make_ws(),
            [_make_step("synthesis", "yosys", "/tmp/synth.log")],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        run_fresh_with_progress(flow, _make_ctx(run_id="exp1"), "myproject", buf)
        plain = _strip_ansi("".join(buf.written))
        assert "  inspect: ecc log synthesis --project myproject --workspace exp1\n" in plain

    def test_step_headers_emitted(self):
        flow = _make_flow(
            _make_ws(),
            [
                _make_step("synthesis", "yosys"),
                _make_step("floorplan", "ecc"),
            ],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), None, buf)
        assert result is True
        plain = _strip_ansi("".join(buf.written))
        assert "> synthesis (yosys)\n" in plain
        assert "> floorplan (ecc)\n" in plain

    def test_run_header_emitted(self, tmp_path):
        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys")],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        run_fresh_with_progress(flow, _make_ctx(), None, buf)
        output = "".join(buf.written)
        assert "[run]" in output
        assert "workspace=" in output

    def test_block_separator_between_steps(self):
        flow = _make_flow(
            _make_ws(),
            [
                _make_step("synthesis", "yosys"),
                _make_step("floorplan", "ecc"),
            ],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), None, buf)
        assert result is True
        output = "".join(buf.written)
        synth_summary = output.find("+ synthesis")
        fp_header = output.find("> floorplan")
        between = output[synth_summary:fp_header]
        assert "\n\n" in between

    def test_failure_summary_includes_status(self):
        def fake_run_step(self, s):
            if s.name == "synthesis":
                return StateEnum.Success
            return StateEnum.Imcomplete

        flow = _make_flow(
            _make_ws(),
            [_make_step("synthesis", "yosys"), _make_step("floorplan", "ecc")],
            fake_run_step,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), None, buf)
        assert result is False
        plain = _strip_ansi("".join(buf.written))
        assert "x floorplan (ecc)" in plain
        assert "incomplete" in plain

    def test_transient_line_shows_log_content(self, tmp_path):
        log_file = tmp_path / "synth.log"

        def fake_run_step(self, s):
            log_file.write_text("Synthesizing module top\n")
            time.sleep(1.0)
            return StateEnum.Success

        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys", str(log_file))],
            fake_run_step,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), None, buf)
        assert result is True
        plain = _strip_ansi("".join(buf.written))
        assert "Synthesizing module top" in plain

        log_pos = plain.find("Synthesizing module top")
        summary_pos = plain.find("+ synthesis")
        assert log_pos >= 0
        assert summary_pos >= 0
        assert log_pos < summary_pos

    def test_transient_shows_waiting_when_no_log(self):
        def fake_run_step(self, s):
            time.sleep(1.0)
            return StateEnum.Success

        flow = _make_flow(
            _make_ws(),
            [_make_step("synthesis", "yosys", "/tmp/nonexistent_synth.log")],
            fake_run_step,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), None, buf)
        assert result is True
        plain = _strip_ansi("".join(buf.written))
        assert "  log: running synthesis, waiting for step log" in plain

    def test_restores_progress_output_after_run_step_redirects_stdio(self, tmp_path, capfd):
        log_file = tmp_path / "placement.log"

        def fake_run_step(self, s):
            redirected = redirect_stdio_to_file(str(log_file))
            print("raw tool stdout")
            sys.stderr.write("Plotting array maps: 57%\n")
            redirected.flush()
            time.sleep(1.0)
            return StateEnum.Success

        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("placement", "dreamplace", str(log_file))],
            fake_run_step,
        )

        result = run_fresh_with_progress(flow, _make_ctx(), "myproj", sys.stderr)
        print("after progress stdout")
        sys.stderr.write("after progress stderr\n")

        captured = capfd.readouterr()
        terminal = _strip_ansi(captured.err)
        step_log = log_file.read_text()

        assert result is True
        assert "> placement (dreamplace)\n" in terminal
        assert "Plotting array maps: 57%" in terminal
        assert "+ placement (dreamplace)" in terminal
        assert "after progress stdout" in captured.out
        assert "after progress stderr" in captured.err

        assert "raw tool stdout" in step_log
        assert "Plotting array maps: 57%" in step_log
        assert "> placement (dreamplace)" not in step_log
        assert "log: waiting for log..." not in step_log
        assert "+ placement (dreamplace)" not in step_log
        assert "after progress stdout" not in step_log
        assert "after progress stderr" not in step_log

    def test_monitor_cleanup_on_run_step_exception(self, tmp_path):
        def raising_run_step(self, s):
            raise RuntimeError("tool crashed")

        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [_make_step("synthesis", "yosys")],
            raising_run_step,
        )

        buf = FakeTTYStderr(isatty_value=True)
        with pytest.raises(RuntimeError, match="tool crashed"):
            run_fresh_with_progress(flow, _make_ctx(), None, buf)

        output = "".join(buf.written)
        assert "\r\x1b[K" in output

    def test_color_enabled_for_tty_text(self, monkeypatch):
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setenv("TERM", "xterm-256color")

        flow = _make_flow(
            _make_ws(),
            [_make_step("synthesis", "yosys")],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        run_fresh_with_progress(flow, _make_ctx(), None, buf)
        output = "".join(buf.written)
        assert "\x1b[36m" in output  # cyan for step header

    def test_color_disabled_for_non_tty(self):
        flow = _make_flow(
            _make_ws(),
            [_make_step("synthesis", "yosys")],
            lambda self, s: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=False)
        run_fresh_with_progress(flow, _make_ctx(), None, buf)
        output = "".join(buf.written)
        for code in (BOLD, CYAN, GREEN, RED, DIM):
            assert code not in output

    def test_progress_run_commits_snapshot_after_each_step(self, tmp_path, monkeypatch):
        committed = []
        sink = SimpleNamespace(
            on_step_completed=lambda step, state, error=None: committed.append(
                (step.name, state, error)
            )
        )
        monkeypatch.setattr(progress, "event_sink_for_workspace", lambda workspace: sink)

        flow = _make_flow(
            _make_ws(str(tmp_path)),
            [
                _make_step("synthesis", "yosys"),
                _make_step("floorplan", "ecc"),
            ],
            lambda self, step: StateEnum.Success,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), None, buf)

        assert result is True
        assert committed == [
            ("synthesis", StateEnum.Success, None),
            ("floorplan", StateEnum.Success, None),
        ]

    def test_progress_run_commits_snapshot_for_failed_step(self, monkeypatch):
        committed = []
        sink = SimpleNamespace(
            on_step_completed=lambda step, state, error=None: committed.append((step.name, state))
        )
        monkeypatch.setattr(progress, "event_sink_for_workspace", lambda workspace: sink)

        def fake_run_step(self, step):
            return StateEnum.Success if step.name == "synthesis" else StateEnum.Imcomplete

        flow = _make_flow(
            _make_ws(),
            [_make_step("synthesis", "yosys"), _make_step("floorplan", "ecc")],
            fake_run_step,
        )

        buf = FakeTTYStderr(isatty_value=True)
        result = run_fresh_with_progress(flow, _make_ctx(), None, buf)

        assert result is False
        assert committed == [
            ("synthesis", StateEnum.Success),
            ("floorplan", StateEnum.Imcomplete),
        ]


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


class TestRunWithStepProgress:
    def _flow(self, tmp_path):
        workspace: Any = _make_ws(str(tmp_path))
        workspace.flow.data = {
            "schema_version": 3,
            "steps": [
                {
                    "name": "synthesis",
                    "runtime": "0:00:03",
                }
            ],
        }
        step = _make_step("synthesis", "yosys", str(tmp_path / "synth.log"))
        return _make_flow(workspace, [step], lambda self, s: StateEnum.Success), step

    def test_rerun_events_render_step_start_and_success(self, tmp_path, monkeypatch):
        flow, step = self._flow(tmp_path)
        delegate = RecordingEventSink()
        monkeypatch.setattr(progress, "event_sink_for_workspace", lambda workspace: delegate)
        seen = []

        def runner(engine_flow, *, event_sink: Any = None):
            seen.append(event_sink)
            event_sink.on_execution_started("rerun", ("synthesis",))
            event_sink.on_step_started(step)
            event_sink.on_step_completed(step, StateEnum.Success)
            event_sink.on_execution_finished("Success", None)
            return "result"

        output = FakeTTYStderr(isatty_value=True)
        result = run_with_step_progress(
            runner,
            flow,
            _make_ctx(run_id="test1"),
            "myproj",
            stderr=output,
        )

        assert result == "result"
        assert seen[0] is not None
        assert seen[0].execution == delegate.execution
        plain = _strip_ansi("".join(output.written))
        assert "[run] test1 workspace=" in plain
        assert "> synthesis (yosys)" in plain
        assert "+ synthesis (yosys) 0:00:03" in plain
        assert "  inspect: ecc log synthesis --project myproj --workspace test1" in plain
        assert delegate.calls == [
            ("execution_started", "rerun", ("synthesis",)),
            ("step_started", "synthesis"),
            ("step_completed", "synthesis", "Success", None),
            ("execution_finished", "Success", None),
        ]

    def test_rerun_failure_renders_failed_step_status(self, tmp_path, monkeypatch):
        flow, step = self._flow(tmp_path)
        monkeypatch.setattr(progress, "event_sink_for_workspace", lambda workspace: None)

        def runner(engine_flow, *, event_sink: Any = None):
            event_sink.on_execution_started("rerun", ("synthesis",))
            event_sink.on_step_started(step)
            event_sink.on_step_completed(step, StateEnum.Imcomplete)
            event_sink.on_execution_finished("Incomplete", None)
            return "result"

        output = FakeTTYStderr(isatty_value=True)
        run_with_step_progress(runner, flow, _make_ctx(), "myproj", stderr=output)

        plain = _strip_ansi("".join(output.written))
        assert "x synthesis (yosys) incomplete 0:00:03" in plain

    def test_plain_mode_invokes_runner_without_progress_sink(self, tmp_path):
        flow, _step = self._flow(tmp_path)
        calls = []

        def runner(engine_flow, **kwargs):
            calls.append(kwargs)
            return "result"

        result = run_with_step_progress(
            runner,
            flow,
            _make_ctx(OutputMode.PLAIN),
            "myproj",
            stderr=FakeTTYStderr(isatty_value=True),
        )

        assert result == "result"
        assert calls == [{}]


class TestRunProgressEventSinkInterleaving:
    """Steps of a parallel analysis wave start and complete interleaved."""

    @pytest.fixture
    def monitors(self, monkeypatch):
        events: list[tuple[str, str]] = []

        def start(renderer, log_path, step_name, **_kwargs):
            events.append(("monitor", step_name))
            return step_name, step_name

        def stop(stop_event, _monitor, timeout=2.0):
            events.append(("stop", stop_event))

        monkeypatch.setattr(progress, "_start_log_monitor", start)
        monkeypatch.setattr(progress, "_stop_log_monitor", stop)
        return events

    def _sink(self, tmp_path, *, delegate=None, verbose=False):
        stream = FakeTTYStderr(isatty_value=True)
        workspace: Any = _make_ws(str(tmp_path))
        workspace.flow.data["steps"] = [
            {
                "name": "drc",
                "runtime": "0:0:7",
                "failure": {
                    "kind": "tool_error",
                    "summary": "Error: violations found",
                    "message": "drc(ecc) worker reported failure",
                },
            },
            {"name": "lvs", "runtime": "0:1:2"},
        ]
        sink = progress.RunProgressEventSink(
            RunProgressRenderer(stream),
            workspace,
            project="myproj",
            run_id=None,
            delegate=delegate,
            verbose=verbose,
        )
        return sink, stream

    @pytest.mark.parametrize("verbose", [False, True])
    def test_verbose_shows_each_finished_stage(self, tmp_path, monitors, verbose):
        sink, stream = self._sink(tmp_path, verbose=verbose)
        drc = _make_step("drc", "ecc", str(tmp_path / "drc.log"))

        sink.on_step_started(drc)
        sink.on_subflow_stage(drc, {"name": "run drc", "state": "Ongoing"})
        sink.on_subflow_stage(drc, {"name": "run drc", "state": "Success", "runtime": "0:1:5"})

        stages = [
            line
            for line in _strip_ansi("".join(stream.written)).splitlines()
            if line.startswith("  - ")
        ]
        assert stages == (["  - run drc success 0:01:05"] if verbose else [])
        assert monitors[-1] == ("monitor", "drc")

    def test_resume_uses_the_original_attempt_boundary(self, tmp_path, monkeypatch):
        log = tmp_path / "sta.log"
        log.write_text("Error: previous attempt\n")
        samples = []

        def start(renderer, log_path, step_name, *, since, **_kwargs):
            tail = progress._IncrementalLogTail(log_path, step_name, since=since)
            samples.append(tail.poll(now=0))
            return None, None

        monkeypatch.setattr(progress, "_start_log_monitor", start)
        sink, stream = self._sink(tmp_path, verbose=True)
        step = _make_step("sta", "ecc", str(log))
        sink.on_step_started(step)
        with log.open("a") as handle:
            handle.write("Error: current attempt\n")
        sink.on_subflow_stage(step, {"name": "load data", "state": "Success"})
        sink.on_step_completed(step, StateEnum.Imcomplete)

        assert samples == ["running sta, waiting for step log 0s...", "Error: current attempt"]
        output = "".join(stream.written)
        assert "previous attempt" not in output
        assert "current attempt" in output

    def test_live_log_follows_most_recent_running_step(self, tmp_path, monitors):
        sink, stream = self._sink(tmp_path)
        drc = _make_step("drc", "ecc", str(tmp_path / "drc.log"))
        lvs = _make_step("lvs", "ecc", str(tmp_path / "lvs.log"))

        sink.on_step_started(drc)
        sink.on_step_started(lvs)
        sink.on_step_completed(drc, StateEnum.Success)
        sink.on_step_completed(lvs, StateEnum.Success)
        sink.close()

        assert monitors == [
            ("monitor", "drc"),
            ("stop", "drc"),
            ("monitor", "lvs"),
            # drc completes while lvs is still running: the line stays on lvs
            ("stop", "lvs"),
            ("monitor", "lvs"),
            ("stop", "lvs"),
        ]
        plain = _strip_ansi("".join(stream.written))
        assert plain.count("> drc (ecc)\n") == 1
        assert plain.count("> lvs (ecc)\n") == 1
        assert "+ drc (ecc) 0:00:07\n" in plain
        assert "+ lvs (ecc) 0:01:02\n" in plain

    def test_live_log_returns_to_earlier_step_when_latest_completes(self, tmp_path, monitors):
        sink, _stream = self._sink(tmp_path)
        drc = _make_step("drc", "ecc", str(tmp_path / "drc.log"))
        lvs = _make_step("lvs", "ecc", str(tmp_path / "lvs.log"))

        sink.on_step_started(drc)
        sink.on_step_started(lvs)
        sink.on_step_completed(lvs, StateEnum.Success)
        sink.on_step_completed(drc, StateEnum.Success)

        assert monitors == [
            ("monitor", "drc"),
            ("stop", "drc"),
            ("monitor", "lvs"),
            ("stop", "lvs"),
            ("monitor", "drc"),
            ("stop", "drc"),
        ]

    def test_failed_sibling_renders_its_own_block_and_keeps_other_running(self, tmp_path, monitors):
        sink, stream = self._sink(tmp_path)
        drc_log = tmp_path / "drc.log"
        drc_log.write_text("Error: violations found\n")
        drc = _make_step("drc", "ecc", str(drc_log))
        lvs = _make_step("lvs", "ecc", str(tmp_path / "lvs.log"))

        sink.on_step_started(drc)
        sink.on_step_started(lvs)
        sink.on_step_completed(drc, StateEnum.Imcomplete)

        plain = _strip_ansi("".join(stream.written))
        assert "x drc (ecc) incomplete 0:00:07\n" in plain
        assert "  reason: Error: violations found (tool_error)\n" in plain
        assert "lvs (ecc)" not in plain.split("x drc")[1]
        assert monitors[-1] == ("monitor", "lvs")

    def test_a_restarted_forked_monitor_never_runs_into_the_next_completion(
        self, tmp_path, monkeypatch
    ):
        def start(renderer, log_path, step_name, **_kwargs):
            # A forked monitor writes through its own copy of the renderer.
            copy.copy(renderer).running(f"tail of {step_name}")
            return step_name, step_name

        monkeypatch.setattr(progress, "_start_log_monitor", start)
        monkeypatch.setattr(progress, "_stop_log_monitor", lambda *_args, **_kwargs: None)
        sink, stream = self._sink(tmp_path)
        drc = _make_step("drc", "ecc", str(tmp_path / "drc.log"))
        lvs = _make_step("lvs", "ecc", str(tmp_path / "lvs.log"))

        sink.on_step_started(drc)
        sink.on_step_started(lvs)
        sink.on_step_completed(lvs, StateEnum.Success)  # the monitor restarts on drc
        sink.on_step_completed(drc, StateEnum.Success)

        written = stream.written
        completion = next(i for i, text in enumerate(written) if text.startswith("+ drc"))
        assert (written[completion - 2 : completion], written[completion]) == (
            ["\r\x1b[K  log: tail of drc", "\r\x1b[K\n"],
            "+ drc (ecc) 0:00:07\n",
        )

    def test_delegate_still_sees_every_event(self, tmp_path, monitors):
        delegate = RecordingEventSink()
        sink, _stream = self._sink(tmp_path, delegate=delegate)
        drc = _make_step("drc", "ecc")
        lvs = _make_step("lvs", "ecc")

        sink.on_step_started(drc)
        sink.on_step_started(lvs)
        sink.on_step_completed(lvs, StateEnum.Success)
        sink.on_step_completed(drc, StateEnum.Success)

        assert delegate.calls == [
            ("step_started", "drc"),
            ("step_started", "lvs"),
            ("step_completed", "lvs", "Success", None),
            ("step_completed", "drc", "Success", None),
        ]
