"""Severity of the lines EDA tools write to a step log.

One classifier for every reader of step logs: the failure record a failed step
leaves in the ledger and the ``ecc log`` viewer. It recognizes the formats the
integrated tools print, after removing terminal color codes:

* Yosys and generic tools: ``ERROR: ...``, ``path:24: ERROR: ...``,
  ``Warning: ...``;
* OpenSTA / OpenROAD style message IDs: ``[ERROR DPL-0036] ...``,
  ``[WARNING STA-0366] ...``;
* ECC-Tools (glog style): ``[STA 20261130 10:20:59 id file.cpp:12 Error func] ...``;
* Python ``logging``: ``[ERROR   ] ...`` and ``... - ERROR - ...``;
* compiler style ``file:line: error: ...``;
* crashes: ``SIGSEGV``, ``Segmentation fault``, ``core dumped``, ``terminate called``.

A line merely containing the word "error" (``"error": null``, ``0 errors``,
``| Failed Clocks | 0 |``) is not an error.
"""

import enum
import re
from collections.abc import Iterable, Iterator
from typing import NamedTuple

TRACEBACK_HEADER = "Traceback (most recent call last):"

#: The last line of a Python traceback: ``ValueError: bad``, ``KeyboardInterrupt``.
EXCEPTION_RE = re.compile(
    r"^[A-Za-z_][\w.]*:\s"
    r"|^[A-Za-z_]\w*(?:Error|Exception|Warning|Interrupt|Exit|Iteration)$"
    r"|^(?:KeyboardInterrupt|SystemExit|StopIteration|GeneratorExit)$"
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# ECC-Tools prefix: [<MODULE> <yyyymmdd> <hh:mm:ss> <id> <file:line> <Level> <func>]
_GLOG = r"^\[[A-Za-z]+ \d{8} [\d:.]+ \S+ \S+ "

_CRASH_RE = re.compile(
    r"\bSIG(?:SEGV|ABRT|BUS|FPE|ILL)\b|Segmentation fault|core dumped|^terminate called"
)
_ERROR_RE = re.compile(
    r"(?:^|:\s)ERROR:\s"
    r"|^\[(?:ERROR|CRITICAL|FATAL)\b"
    rf"|{_GLOG}(?:Error|Fatal)\b"
    r"|^(?:Error|ERROR|Fatal|FATAL)\b"
    r"|^(?:error|fatal error):"
    r"|:\d+(?::\d+)?:\s*(?:fatal\s+)?error\b"
    r"| - (?:ERROR|CRITICAL) - "
)
_WARNING_RE = re.compile(
    r"(?:^|:\s)(?:WARNING|Warning):\s"
    r"|^\[(?:WARNING|WARN)\b"
    rf"|{_GLOG}Warn(?:ing)?\b"
    r"|^(?:Warning|WARNING|WARN)\b"
    r"|^warning:"
    r"|:\d+(?::\d+)?:\s*warning\b"
    r"| - WARNING - "
)
# The ID that names a message independently of its arguments.
_MESSAGE_ID_RE = re.compile(
    r"^\[(?:ERROR|WARNING|WARN)\s+([A-Z]+-\d+)\]|^\[[A-Za-z]+ \d{8} [\d:.]+ \S+ (\S+:\d+) "
)


class LineLevel(enum.Enum):
    CRASH = "crash"
    ERROR = "error"
    WARNING = "warning"


class LeveledLine(NamedTuple):
    line_no: int
    level: LineLevel
    text: str


def strip_ansi(line: str) -> str:
    return _ANSI_RE.sub("", line)


def line_level(line: str) -> LineLevel | None:
    """The severity of one log line, or None for an ordinary line."""
    text = strip_ansi(line).strip()
    if _CRASH_RE.search(text):
        return LineLevel.CRASH
    if _ERROR_RE.search(text):
        return LineLevel.ERROR
    if _WARNING_RE.search(text):
        return LineLevel.WARNING
    return None


def leveled_lines(lines: Iterable[str]) -> Iterator[LeveledLine]:
    """The error, crash and warning lines of a log, numbered from 1.

    The exception line that ends a Python traceback is an error.
    """
    in_traceback = False
    for line_no, line in enumerate(lines, start=1):
        text = strip_ansi(line).strip()
        if text == TRACEBACK_HEADER:
            in_traceback = True
            continue
        if in_traceback:
            if not text or line[:1] in (" ", "\t"):
                continue
            in_traceback = False
            if EXCEPTION_RE.match(text):
                yield LeveledLine(line_no, LineLevel.ERROR, text)
                continue
        level = line_level(text)
        if level is not None:
            yield LeveledLine(line_no, level, text)


def message_id(text: str) -> str:
    """The tool's message ID (``STA-0366``, ``file.cpp:12``), else the text itself."""
    match = _MESSAGE_ID_RE.match(text)
    if match is None:
        return text
    return match.group(1) or match.group(2)


# DreamPlace global placement:
# "iteration  600, (...), Obj ..., HPWL 2.07E+06, Overflow 9.8E-01, ..."
_PLACEMENT_ITERATION = re.compile(
    r"\biteration\s+(\d+),.*?\bHPWL ([-+.\dEe]+),\s*Overflow ([-+.\dEe]+)"
)


def progress_fields(line: str) -> dict[str, int | float] | None:
    """How far a tool is, read from one of its progress lines; None for other lines."""
    match = _PLACEMENT_ITERATION.search(strip_ansi(line))
    if match is None:
        return None
    return {
        "iteration": int(match.group(1)),
        "hpwl": float(match.group(2)),
        "overflow": float(match.group(3)),
    }
