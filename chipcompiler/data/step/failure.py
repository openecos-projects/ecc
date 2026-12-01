"""The failure record a step that did not finish leaves in the ledger.

When a step ends Incomplete, its ledger record (``home/flow.json`` and the
step's ``state.json``) carries ``failure``: what kind of failure it was, one
line saying why, and the step-log lines that show it. Every consumer reads the
same record: ``ecc run`` / ``ecc status`` output, ECOS Studio and agents.

``kind`` is a stable code:

* ``tool_error``: the tool reported a failure;
* ``tool_crash``: the tool was killed by a signal (SIGSEGV, SIGABRT, ...);
* ``outputs_missing``: the tool finished but did not write the step outputs;
* ``cancelled``: the run was cancelled while the step ran;
* ``interrupted``: the ECC process running the step stopped before the step
  finished (killed, machine restarted); recorded when the run is reaped;
* ``engine_error``: ECC itself could not run or record the step;
* ``input_error``: a design input or setting is wrong (a recognized cause);
* ``missing_tool``: the step's tool is not installed (a recognized cause);
* ``gate_blocked``: the step did not run because the checklist of a step
  before it is blocked (``checklist_gate_failure``); the step keeps its state.

A failure whose cause ECC recognizes also has ``code`` and ``hint``, and the
kind of that cause (``chipcompiler.data.step.causes``).
"""

import enum
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from chipcompiler.utility.tool_log import (
    LeveledLine,
    LineLevel,
    leveled_lines,
    line_level,
    message_id,
    strip_ansi,
)

#: Error lines kept as evidence, the last distinct ones in the log.
MAX_ERROR_LINES = 3
#: Warnings kept before a crash; a crash is often explained by an earlier warning.
MAX_CRASH_CLUES = 2
#: Log lines shown when the log has no error line.
MAX_TAIL_LINES = 3
MAX_TEXT_LENGTH = 300


class FailureKind(enum.StrEnum):
    TOOL_ERROR = "tool_error"
    TOOL_CRASH = "tool_crash"
    OUTPUTS_MISSING = "outputs_missing"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    ENGINE_ERROR = "engine_error"
    INPUT_ERROR = "input_error"
    MISSING_TOOL = "missing_tool"
    GATE_BLOCKED = "gate_blocked"


class FailureEvidence(TypedDict):
    line: int
    #: ``error``, ``crash`` or ``warning``; ``context`` for an ordinary line among the
    #: last lines of a log that has no error line.
    level: str
    text: str


class StepFailure(TypedDict):
    kind: str
    #: One line saying why the step failed: the log's root error, else ``message``.
    summary: str
    #: What ECC observed (worker exit code, missing outputs, ...).
    message: str
    #: The step log, relative to the workspace.
    log: NotRequired[str]
    evidence: NotRequired[list[FailureEvidence]]
    #: A recognized cause: its stable code and what to do about it.
    code: NotRequired[str]
    hint: NotRequired[str]


def step_failure(
    kind: FailureKind,
    message: str,
    *,
    log_file: str | os.PathLike | None,
    workspace_dir: str | os.PathLike,
) -> StepFailure:
    """The failure record of a step, with the evidence its log holds and its cause."""
    failure: StepFailure = {"kind": kind.value, "summary": message, "message": message}
    if kind in (FailureKind.CANCELLED, FailureKind.INTERRUPTED):
        return failure
    lines = _read_lines(log_file)
    leveled = list(leveled_lines(lines or []))
    if lines is not None and log_file is not None:
        failure["log"] = _relative(Path(log_file), Path(workspace_dir))
        _add_log_evidence(failure, kind, lines, leveled)

    from chipcompiler.data.step.causes import recognize_cause

    cause = recognize_cause(message, lines or [], leveled)
    if cause is not None:
        failure.update(kind=cause.kind.value, code=cause.code, hint=cause.hint)
    return failure


def checklist_gate_failure(prerequisite: Mapping[str, Any]) -> StepFailure:
    """Why the checklist gate kept a step from running: *prerequisite*'s blocked items."""
    name = str(prerequisite.get("name") or "the previous step")
    checklist = prerequisite.get("checklist_status")
    items = checklist.get("failed_items") if isinstance(checklist, Mapping) else None
    blocked = ", ".join(str(item) for item in items or []) or "its checklist is blocked"
    summary = _clip(f"blocked by the checklist of {name}: {blocked}")
    return {
        "kind": FailureKind.GATE_BLOCKED.value,
        "summary": summary,
        "message": summary,
        "code": "checklist.prerequisite_blocked",
        "hint": f"The checklist of {name} blocks the steps after it; ecc report checklist "
        "shows why. Fix the cause and run the flow again.",
    }


def _add_log_evidence(
    failure: StepFailure, kind: FailureKind, lines: list[str], leveled: list[LeveledLine]
) -> None:
    """The summary and evidence lines of the step log."""
    errors = _last_distinct(
        [line for line in leveled if line.level is not LineLevel.WARNING],
        MAX_ERROR_LINES,
        key=lambda line: line.text,
    )
    if not errors:
        tail = [(line_no, text) for line_no, text in enumerate(lines, start=1) if text.strip()]
        if tail:
            failure["evidence"] = [
                _evidence(line_no, _tail_level(text), text)
                for line_no, text in tail[-MAX_TAIL_LINES:]
            ]
        return
    failure["summary"] = _clip(errors[0].text)
    crash = next((line for line in errors if line.level is LineLevel.CRASH), None)
    if crash is not None:
        if kind in (FailureKind.TOOL_ERROR, FailureKind.OUTPUTS_MISSING):
            failure["kind"] = FailureKind.TOOL_CRASH.value
        warnings = [
            line
            for line in leveled
            if line.level is LineLevel.WARNING and line.line_no < crash.line_no
        ]
        clues = _last_distinct(warnings, MAX_CRASH_CLUES, key=lambda line: message_id(line.text))
        errors = sorted([*clues, *errors])
    failure["evidence"] = [_evidence(line.line_no, line.level.value, line.text) for line in errors]


def _tail_level(text: str) -> str:
    level = line_level(text)
    return level.value if level is not None else "context"


def _last_distinct(lines: list[LeveledLine], limit: int, *, key) -> list[LeveledLine]:
    """The last *limit* lines with distinct keys, in log order."""
    kept: dict[str, LeveledLine] = {}
    for line in reversed(lines):
        if len(kept) == limit:
            break
        kept.setdefault(key(line), line)
    return sorted(kept.values())


def _evidence(line_no: int, level: str, text: str) -> FailureEvidence:
    return {"line": line_no, "level": level, "text": _clip(strip_ansi(text).strip())}


def _clip(text: str) -> str:
    return text if len(text) <= MAX_TEXT_LENGTH else text[: MAX_TEXT_LENGTH - 1] + "…"


def _read_lines(log_file: str | os.PathLike | None) -> list[str] | None:
    if not log_file:
        return None
    try:
        return Path(log_file).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def _relative(path: Path, workspace_dir: Path) -> str:
    try:
        return path.resolve().relative_to(workspace_dir.resolve()).as_posix()
    except ValueError:
        return str(path)
