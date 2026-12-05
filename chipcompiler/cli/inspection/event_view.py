"""``ecc log --events``: the events of one run, filtered.

The run is the one with ``--run-id``, else the latest run of the workspace that
wrote an event log (``log/<run_id>.events.jsonl``, see
``chipcompiler.engine.events``). Filters keep the events of one step, of some
event types, at or above a level, and the last ``--limit`` of what remains.

``--json`` gives each event as written. The other modes give its flat fields
(``seq``, ``time``, ``event``, ``level``, ``step``, ``tool``, ``message``);
the nested ``data`` is in ``--json`` only.
"""

import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

LEVELS = ("info", "warning", "error")
_SUFFIX = ".events.jsonl"
_FLAT_FIELDS = ("seq", "time", "event", "level", "step", "tool", "message")


def events_file(workspace_dir: str, run_id: str | None) -> Path | None:
    """The event log of *run_id*, or of the latest run that wrote one."""
    log_dir = Path(workspace_dir) / "log"
    if run_id:
        path = log_dir / f"{run_id}{_SUFFIX}"
        return path if path.is_file() else None
    candidates = list(log_dir.glob(f"*{_SUFFIX}")) if log_dir.is_dir() else []
    return max(candidates, key=lambda path: path.stat().st_mtime, default=None)


def read_events(path: Path) -> list[dict[str, Any]]:
    """The events of a log; a line a crashed run left half-written is skipped."""
    events = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def select_events(
    events: Iterable[Mapping[str, Any]],
    *,
    step: str | None,
    types: tuple[str, ...],
    level: str | None,
    limit: int | None,
) -> list[Mapping[str, Any]]:
    floor = LEVELS.index(level) if level else 0
    selected = [
        event
        for event in events
        if (step is None or event.get("step") == step)
        and (not types or event.get("event") in types)
        and _rank(event.get("level")) >= floor
    ]
    return selected[-limit:] if limit else selected


def event_records(
    events: Iterable[Mapping[str, Any]], *, workspace_dir: str, path: Path, json_output: bool
) -> list[dict[str, Any]]:
    source = os.path.relpath(path, workspace_dir)
    if json_output:
        return [{"source": source, **event} for event in events]
    return [
        {"source": source, **{key: event[key] for key in _FLAT_FIELDS if key in event}}
        for event in events
    ]


def _rank(level: object) -> int:
    return LEVELS.index(level) if level in LEVELS else 0
