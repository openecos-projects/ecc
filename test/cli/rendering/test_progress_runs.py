import copy
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

import chipcompiler.cli.rendering.progress as progress
from chipcompiler.cli.core.types import OutputMode
from chipcompiler.cli.rendering.pretty import BOLD, CYAN, DIM, GREEN, RED
from chipcompiler.cli.rendering.progress import (
    RunProgressRenderer,
    run_with_step_progress,
)
from chipcompiler.data import StateEnum
from chipcompiler.utility.log import redirect_stdio_to_file
from test.cli.rendering.progress_helpers import (
    FakeTTYStderr,
    RecordingEventSink,
    _make_ctx,
    _make_flow,
    _make_step,
    _make_ws,
    _strip_ansi,
    run_fresh_with_progress,
)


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
