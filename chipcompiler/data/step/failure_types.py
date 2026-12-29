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
kind of that cause (``chipcompiler.data.step.causes``). A likely cause keeps the
kind ECC observed, and its hint says that it is likely.
"""

import enum
import re
from dataclasses import dataclass, field
from typing import NotRequired, TypedDict

from chipcompiler.diagnostics.core.model import RemediationAction

#: Distinct error lines kept as evidence: the first and the last ones.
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
    #: One line saying why the step failed: the first of the errors the log ends with,
    #: else ``message``, with such an error as a possible reason when it is not certain.
    summary: str
    #: What ECC observed (worker exit code, missing outputs, ...).
    message: str
    #: The step log, relative to the workspace.
    log: NotRequired[str]
    evidence: NotRequired[list[FailureEvidence]]
    #: A recognized cause: its stable code and what to do about it.
    code: NotRequired[str]
    hint: NotRequired[str]
    confidence: NotRequired[str]
    substage: NotRequired[str]
    cause_step: NotRequired[str]
    blocked_steps: NotRequired[list[str]]
    affected_steps: NotRequired[list[str]]
    recovery_start_step: NotRequired[str]
    facts: NotRequired[dict[str, object]]
    actions: NotRequired[list[RemediationAction]]


@dataclass(frozen=True)
class Cause:
    code: str
    #: The kind of the cause; None when it is only likely.
    kind: FailureKind | None
    hint: str
    facts: dict[str, object] = field(default_factory=dict)
    actions: list[RemediationAction] = field(default_factory=list)
    confidence: str = "confirmed"


_NON_NEGATIVE_EXIT_RE = re.compile(r"\bexited with code [0-9]+\b")
_FATAL_SIGNAL_PATTERNS: tuple[tuple[int, str, str, re.Pattern[str]], ...] = (
    (11, "SIGSEGV", "tool.segfault", re.compile(r"\bexited with code -11(?!\d)")),
    (6, "SIGABRT", "tool.abort", re.compile(r"\bexited with code -6(?!\d)")),
    (7, "SIGBUS", "tool.bus_error", re.compile(r"\bexited with code -7(?!\d)")),
    (8, "SIGFPE", "tool.floating_point_exception", re.compile(r"\bexited with code -8(?!\d)")),
    (4, "SIGILL", "tool.illegal_instruction", re.compile(r"\bexited with code -4(?!\d)")),
)

_FATAL_SIGNAL_BY_CODE: dict[int, tuple[int, str, str]] = {
    -11: (11, "SIGSEGV", "tool.segfault"),
    -6: (6, "SIGABRT", "tool.abort"),
    -7: (7, "SIGBUS", "tool.bus_error"),
    -8: (8, "SIGFPE", "tool.floating_point_exception"),
    -4: (4, "SIGILL", "tool.illegal_instruction"),
}

_KILLED_RE = re.compile(r"\bexited with code -9(?!\d)")


def confirmed_fatal_signal(
    message: str,
    *,
    raw_returncode: int | None = None,
) -> tuple[int, str, str] | None:
    """Return (signal_number, signal_name, canonical_code) ONLY from independent wait-status
    (P0-14).

    Arbitrary log/message text (such as `hello exited with code -4` or `signal=SIGILL`)
    WITHOUT an authoritative negative wait-status `raw_returncode` can NEVER confirm a native crash!
    """
    _ = message
    if isinstance(raw_returncode, int) and not isinstance(raw_returncode, bool):
        return _FATAL_SIGNAL_BY_CODE.get(raw_returncode)
    return None


def was_killed(message: str, *, raw_returncode: int | None = None) -> bool:
    """Whether independent wait-status confirmed that the process was killed by SIGKILL (-9)
    (P0-14).
    """
    _ = message
    if isinstance(raw_returncode, int) and not isinstance(raw_returncode, bool):
        return raw_returncode == -9
    return False


def basic_failure(kind: FailureKind, message: str) -> StepFailure:
    """Build the base ledger record, including for a process interrupted without a log."""
    return {"kind": kind.value, "summary": message, "message": message}
