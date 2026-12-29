import re
import threading
import time
from pathlib import Path
from typing import Any

import chipcompiler.cli.rendering.progress as progress
from chipcompiler.cli.core.types import CommandContext, OutputMode
from chipcompiler.cli.rendering.progress import (
    run_progress_event_sink,
)
from chipcompiler.data import LogPaths, StateEnum
from chipcompiler.engine import ExecutionPlan, execute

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
