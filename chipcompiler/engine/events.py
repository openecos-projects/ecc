"""The run event log: ``<workspace>/log/<run_id>.events.jsonl``.

A run with a run id appends one JSON object per line as it goes, so a reader
can follow it live (ECOS Studio, an agent, ``tail -f``) or read it afterwards.
Every event has::

    {"schema_version": 1, "seq": 3, "time": "2026-11-30T16:28:29.763+08:00",
     "run_id": "...", "event": "step.finished", "level": "error",
     "step": "synthesis", "tool": "yosys",
     "message": "synthesis (yosys) failed (tool_error): ERROR: Module `top' not found!",
     "data": {...}}

``step``/``tool`` appear on step events and ``data`` when the event has any.
``message`` is one line a person can read; ``data`` holds the fields a program
reads. The events:

* ``run.started``: ``data.intent`` (``run``/``rerun``), ``data.steps``,
  ``data.ecc_version``, ``data.pid``, and, when known, ECC's ``build_commit``
  and the ``execution_budget`` (limits, independent of actual utilization);
* ``step.started``: ``data.log`` (the step log, relative to the workspace);
* ``stage.updated``: a stage inside a step started or finished; ``data`` is
  the stage record (``name``, ``state``, ``runtime``, ``peak memory (mb)``);
* ``step.skipped``: the step already succeeded or is marked Skipped;
  ``data.status``;
* ``step.progress``: sampled every 30 seconds, emitted on the first sample and
  on change: ``data.elapsed_s`` and ``data.line`` (last line of this attempt),
  with ``iteration``, ``hpwl`` and ``overflow`` for DreamPlace or
  ``completed_corners`` and ``total_corners`` for multi-corner analysis;
* ``step.finished``: ``data.status``, ``runtime``, ``peak_memory_mb``,
  ``active_generation_id`` for a committed success,
  ``checklist_status`` and, for a step that did not finish, ``failure`` (the
  ledger's failure record, see ``chipcompiler.data.step.failure``);
* ``step.metrics``: after a step that succeeded and has metrics:
  ``data.metrics``, each ``{"id", "value", "unit"}``;
* ``step.parameters``: after a step that used parameters not at their
  defaults: ``data.parameters``, each ``{"param", "value", "default",
  "source"}``;
* ``step.notice``: a decision the step's tool made on its own, such as
  ignoring a setting, as the step's ledger record keeps it
  (``chipcompiler.data.step.notices``): ``data.code``, ``data.param`` and
  ``data.values``; ``level`` is ``warning``, or ``info`` when the setting was
  at its default;
* ``run.finished``: ``data.status`` (``succeeded``, ``failed``,
  ``cancelled`` or ``interrupted``), ``executed_steps``, ``failed_steps`` and
  ``error`` (the engine's own error text) when the run stopped on one; the
  message names the first failed step with the kind and summary of its
  failure record, as its ``step.finished`` does.

``level`` is ``info``, ``warning`` (an advisory step that did not pass, a notice) or
``error``. Writing the log never fails a run: when the file cannot be written
the run goes on and logs one warning.
"""

import json
import logging
import os
import re
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from chipcompiler.data.types import ADVISORY_FLOW_STEPS, StateEnum, is_finished_step_state
from chipcompiler.engine.step.outcome import changed_parameters, step_metrics
from chipcompiler.utility import threads, version
from chipcompiler.utility.tool_log import LogMark, progress_fields, read_log_tail_since

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
#: Seconds between progress samples of a running step.
PROGRESS_INTERVAL = 30.0
#: Metrics every physical step records; the message of ``step.metrics`` names
#: only the others, which are what the step itself measured.
_DESIGN_STATS = frozenset(
    {
        "clock_area",
        "clock_count",
        "core_area",
        "core_utilization",
        "die_area",
        "die_height",
        "die_utilization",
        "die_width",
        "instance_area",
        "instance_count",
        "io_pad_area",
        "io_pad_count",
        "io_pin_count",
        "macro_area",
        "macro_count",
        "net_count",
        "std_cell_area",
        "std_cell_count",
        "peak_memory_mb",
        "runtime_seconds",
    }
)
_MAX_NAMED_METRICS = 4


def events_path(workspace_dir: str | os.PathLike, run_id: str) -> Path:
    return Path(workspace_dir) / "log" / f"{run_id}.events.jsonl"


def _execution_facts(workspace: Any, max_parallel_steps: int | None) -> dict:
    """Record the controller's own limits, without probing any native executable."""
    from chipcompiler.engine.step.launch import is_enabled

    budget: dict[str, int | bool] = {}
    facts: dict[str, object] = {"execution_budget": budget}
    with suppress(AttributeError, ImportError, OSError, ValueError):
        commit = version.build_commit()
        if isinstance(commit, str) and re.fullmatch("[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", commit):
            facts["build_commit"] = commit.lower()
    with suppress(ValueError, OSError):
        explicit = threads.env_thread_budget()
        budget["threads"] = explicit or threads.thread_budget()
        budget["explicit_threads"] = explicit is not None
    with suppress(AttributeError, ValueError):
        budget["parallel_enabled"] = is_enabled(workspace)
    if type(max_parallel_steps) is int and max_parallel_steps > 0:
        budget["max_parallel_steps"] = max_parallel_steps
    return facts


@dataclass
class _RunningStep:
    step: Any
    started_monotonic: float
    log_file: str | os.PathLike | None
    log_mark: LogMark | None
    last_emitted_key: tuple[str, tuple[tuple[str, int | float], ...]] | None = None


class RunEventLog:
    """Translates the engine's execution callbacks into events of one run."""

    def __init__(self, workspace: Any, run_id: str, *, max_parallel_steps: int | None = None):
        self._workspace = workspace
        self._run_id = run_id
        self._max_parallel_steps = max_parallel_steps
        self._path = events_path(workspace.directory, run_id)
        self._seq = 0
        self._writable = True
        self._executed: list[str] = []
        self._failed: list[str] = []
        # Callbacks and the progress thread both write events.
        self._lock = threading.Lock()
        self._running: dict[str, _RunningStep] = {}
        self._stop = threading.Event()
        self._progress: threading.Thread | None = None

    def on_execution_started(self, intent: str, step_ids: tuple[str, ...]) -> None:
        from chipcompiler import __version__

        steps: list[Any] = list(step_ids) or [step.get("name") for step in self._ledger_steps()]
        span = f": {steps[0]} -> {steps[-1]}" if steps else ""
        facts = _execution_facts(self._workspace, self._max_parallel_steps)
        # Reading native code and Liberty files can be expensive on NFS. It is
        # only requested by the invoking process, never by a saved design.
        if os.environ.get("ECC_TUNING_VERIFY_INPUTS") == "1":
            from chipcompiler.engine.identity.collect import collect_identities

            tools = {
                tool for row in self._ledger_steps() if isinstance(tool := row.get("tool"), str)
            }
            facts.update(collect_identities(self._workspace, tools))
        self._emit(
            "run.started",
            f"run started, {len(steps)} step{'s' if len(steps) != 1 else ''}{span}",
            data={
                "intent": intent,
                "steps": steps,
                "ecc_version": __version__,
                "pid": os.getpid(),
                **facts,
            },
        )
        self._progress = threading.Thread(
            target=self._report_progress, name="ecc-run-progress", daemon=True
        )
        self._progress.start()

    def on_step_started(self, step: Any) -> None:
        log_file = getattr(getattr(step, "log", None), "file", None)
        running = _RunningStep(step, time.monotonic(), log_file, LogMark.take(log_file))
        with self._lock:
            self._running[step.name] = running
        self._emit(
            "step.started",
            f"{_tag(step)} started",
            step=step,
            data={"log": self._relative(log_file)},
        )

    def on_subflow_stage(self, step: Any, stage: dict) -> None:
        state = str(stage.get("state", "")).lower()
        runtime = stage.get("runtime") if state != StateEnum.Ongoing.value.lower() else None
        message = f"{_tag(step)}: {stage.get('name', '')} {state}"
        if runtime:
            message += f" {runtime}"
        self._emit("stage.updated", message, step=step, data=stage)

    def on_step_skipped(self, step: Any) -> None:
        status = str(self._ledger_step(step).get("state", "")).lower()
        self._emit(
            "step.skipped", f"{_tag(step)} skipped: {status}", step=step, data={"status": status}
        )

    def on_step_completed(self, step: Any, state: Any, _error: str | None = None) -> None:
        with self._lock:
            self._running.pop(step.name, None)
        self._finish_step(step, state)
        self._report_outcome(step, succeeded=is_finished_step_state(getattr(state, "value", state)))

    def _finish_step(self, step: Any, state: Any) -> None:
        record = self._ledger_step(step)
        state_value = str(getattr(state, "value", state))
        status = state_value.lower()
        data: dict[str, Any] = {
            "status": status,
            "runtime": record.get("runtime"),
            "peak_memory_mb": record.get("peak memory (mb)"),
        }
        checklist = record.get("checklist_status")
        if isinstance(checklist, dict) and checklist.get("status"):
            data["checklist_status"] = checklist["status"]
        if is_finished_step_state(state_value):
            generation = record.get("active_generation_id")
            if (
                state_value == StateEnum.Success.value
                and isinstance(generation, str)
                and generation
            ):
                data["active_generation_id"] = generation
            self._executed.append(step.name)
            self._emit(
                "step.finished",
                f"{_tag(step)} {status} in {record.get('runtime') or '?'}",
                step=step,
                data=data,
            )
            return
        failure = record.get("failure")
        if isinstance(failure, dict):
            data["failure"] = failure
            reason = f" ({failure.get('kind')}): {failure.get('summary')}"
        else:
            reason = ""
        advisory = step.name in ADVISORY_FLOW_STEPS and state_value == StateEnum.Imcomplete.value
        if not advisory:
            self._failed.append(step.name)
        self._emit(
            "step.finished",
            f"{_tag(step)} {'did not pass' if advisory else 'failed'}{reason}",
            level="warning" if advisory else "error",
            step=step,
            data=data,
        )

    def _report_outcome(self, step: Any, *, succeeded: bool) -> None:
        """What the finished step recorded: metrics, changed parameters, tool decisions."""
        directory = getattr(step, "directory", None)
        metrics_file = getattr(getattr(step, "analysis", None), "qor_metrics", None)
        metrics = step_metrics(metrics_file) if succeeded else []
        if metrics:
            named = [m for m in metrics if m["id"] not in _DESIGN_STATS][:_MAX_NAMED_METRICS]
            summary = ", ".join(f"{m['id']} {m['value']}{_unit(m['unit'])}" for m in named)
            self._emit(
                "step.metrics",
                f"{_tag(step)}: {summary or f'{len(metrics)} metrics'}",
                step=step,
                data={"metrics": metrics},
            )
        parameters = changed_parameters(directory) if directory else []
        if parameters:
            settings = ", ".join(
                f"{p.get('param')}={p.get('value')} ({p.get('source')})" for p in parameters
            )
            self._emit(
                "step.parameters",
                f"{_tag(step)} used {settings}",
                step=step,
                data={"parameters": parameters},
            )
        notices = self._ledger_step(step).get("notices")
        for notice in notices if isinstance(notices, list) else []:
            self._emit(
                "step.notice",
                f"{_tag(step)}: {notice.get('message')}",
                level=str(notice.get("level") or "warning"),
                step=step,
                data={key: notice[key] for key in ("code", "param", "values") if key in notice},
            )

    def _report_progress(self) -> None:
        """Report the first sample and subsequent changes, not just elapsed time."""
        while not self._stop.wait(PROGRESS_INTERVAL):
            with self._lock:
                steps = list(self._running.values())
            for running in steps:
                step = running.step
                lines, _ = read_log_tail_since(running.log_file, running.log_mark)
                line = _clip(lines[-1]) if lines else ""
                fields = next(filter(None, map(progress_fields, reversed(lines))), {})
                where = line
                if "iteration" in fields:
                    where = f"iteration {fields['iteration']}, overflow {fields['overflow']:.3g}"
                elif "completed_corners" in fields:
                    where = line.split("[progress] ", 1)[-1]
                key = (where, tuple(sorted(fields.items())))
                if key == running.last_emitted_key:
                    continue
                running.last_emitted_key = key
                elapsed = int(time.monotonic() - running.started_monotonic)
                message = f"{_tag(step)} running {_clock(elapsed)}"
                with self._lock:
                    if self._running.get(step.name) is running:
                        self._write(
                            "step.progress",
                            f"{message}: {where}" if where else message,
                            level="info",
                            step=step,
                            data={"elapsed_s": elapsed, "line": line, **fields},
                        )

    def on_execution_finished(self, state: str, error: str | None) -> None:
        self._stop.set()
        if self._progress is not None:
            self._progress.join()
        cancel = getattr(self._workspace, "_ecc_cancel_event", None)
        if state == StateEnum.Success.value:
            status = "succeeded"
        elif cancel is not None and cancel.is_set():
            # A cancel stops the running step (Incomplete) or the run at a
            # step boundary (an exception): either way the user cancelled it.
            status = "cancelled"
        elif state == StateEnum.Imcomplete.value:
            status = "failed"
        else:
            status = "interrupted"
        message = f"run {status}"
        failed = self._failed[0] if self._failed else None
        failure = self._ledger_failure(failed)
        if failure is not None:
            # What the step recorded says why; the engine's error only says that it failed.
            message += f" at {failed} ({failure.get('kind')}): {failure.get('summary')}"
        else:
            if failed:
                message += f" at {failed}"
            if error:
                message += f": {error.removeprefix(f'{failed}: ')}"
        data: dict[str, Any] = {
            "status": status,
            "executed_steps": self._executed,
            "failed_steps": self._failed,
        }
        if error:
            data["error"] = error
        self._emit(
            "run.finished",
            message,
            level="info" if status == "succeeded" else "error",
            data=data,
        )

    def _emit(
        self,
        event: str,
        message: str,
        *,
        level: str = "info",
        step: Any = None,
        data: dict | None = None,
    ) -> None:
        with self._lock:
            self._write(event, message, level=level, step=step, data=data)

    def _write(self, event: str, message: str, *, level: str, step: Any, data: dict | None) -> None:
        if not self._writable:
            return
        self._seq += 1
        record: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "seq": self._seq,
            "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "run_id": self._run_id,
            "event": event,
            "level": level,
        }
        if step is not None:
            record["step"] = step.name
            record["tool"] = step.tool
        record["message"] = message
        if data:
            record["data"] = data
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError:
            self._writable = False
            logger.warning("cannot write the run event log %s", self._path, exc_info=True)

    def _ledger_steps(self) -> list[dict]:
        steps = getattr(getattr(self._workspace, "flow", None), "data", {}).get("steps", [])
        return [step for step in steps if isinstance(step, dict)]

    def _ledger_step(self, step: Any) -> dict:
        return next(
            (
                record
                for record in self._ledger_steps()
                if record.get("name") == step.name and record.get("tool") == step.tool
            ),
            {},
        )

    def _ledger_failure(self, name: str | None) -> dict | None:
        """The failure record of the step called *name*, when it has one."""
        if name is None:
            return None
        for record in self._ledger_steps():
            if record.get("name") == name and isinstance(record.get("failure"), dict):
                return record["failure"]
        return None

    def _relative(self, path: str | None) -> str | None:
        if not path:
            return None
        workspace_dir = Path(self._workspace.directory).resolve()
        try:
            return Path(path).resolve().relative_to(workspace_dir).as_posix()
        except ValueError:
            return path


def _tag(step: Any) -> str:
    return f"{step.name} ({step.tool})"


def _unit(unit: Any) -> str:
    return "" if unit in (None, "", "count") else f" {unit}"


def _clock(seconds: int) -> str:
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


_MAX_LINE = 200


def _clip(line: str) -> str:
    return line if len(line) <= _MAX_LINE else line[: _MAX_LINE - 3] + "..."
