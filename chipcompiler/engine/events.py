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
  ``data.ecc_version``, ``data.pid``;
* ``step.started``: ``data.log`` (the step log, relative to the workspace);
* ``stage.updated``: a stage inside a step started or finished; ``data`` is
  the stage record (``name``, ``state``, ``runtime``, ``peak memory (mb)``);
* ``step.skipped``: the step already succeeded or is marked Skipped;
  ``data.status``;
* ``step.finished``: ``data.status``, ``runtime``, ``peak_memory_mb``,
  ``checklist_status`` and, for a step that did not finish, ``failure`` (the
  ledger's failure record, see ``chipcompiler.data.step.failure``);
* ``run.finished``: ``data.status`` (``succeeded``, ``failed``,
  ``cancelled`` or ``interrupted``), ``executed_steps``, ``failed_steps`` and
  ``error`` when the run stopped on an exception.

``level`` is ``info``, ``warning`` (an advisory step that did not pass) or
``error``. Writing the log never fails a run: when the file cannot be written
the run goes on and logs one warning.
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from chipcompiler.data import ADVISORY_FLOW_STEPS, StateEnum, is_finished_step_state

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1


def events_path(workspace_dir: str | os.PathLike, run_id: str) -> Path:
    return Path(workspace_dir) / "log" / f"{run_id}.events.jsonl"


class RunEventLog:
    """Translates the engine's execution callbacks into events of one run."""

    def __init__(self, workspace: Any, run_id: str):
        self._workspace = workspace
        self._run_id = run_id
        self._path = events_path(workspace.directory, run_id)
        self._seq = 0
        self._writable = True
        self._executed: list[str] = []
        self._failed: list[str] = []

    def on_execution_started(self, intent: str, step_ids: tuple[str, ...]) -> None:
        from chipcompiler import __version__

        steps = list(step_ids) or [step.get("name") for step in self._ledger_steps()]
        span = f": {steps[0]} -> {steps[-1]}" if steps else ""
        self._emit(
            "run.started",
            f"run started, {len(steps)} step{'s' if len(steps) != 1 else ''}{span}",
            data={"intent": intent, "steps": steps, "ecc_version": __version__, "pid": os.getpid()},
        )

    def on_step_started(self, step: Any) -> None:
        self._emit(
            "step.started",
            f"{_tag(step)} started",
            step=step,
            data={"log": self._relative(getattr(getattr(step, "log", None), "file", None))},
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

    def on_execution_finished(self, state: str, error: str | None) -> None:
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
        if self._failed:
            message += f" at {self._failed[0]}"
        if error:
            message += f": {error}"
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
