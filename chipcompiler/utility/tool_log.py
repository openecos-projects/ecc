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
import os
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from typing import BinaryIO, NamedTuple

TRACEBACK_HEADER = "Traceback (most recent call last):"

#: The last line of a Python traceback: ``ValueError: bad``, ``KeyboardInterrupt``.
EXCEPTION_RE = re.compile(
    r"^[A-Za-z_][\w.]*:\s"
    r"|^[A-Za-z_]\w*(?:Error|Exception|Warning|Interrupt|Exit|Iteration)$"
    r"|^(?:KeyboardInterrupt|SystemExit|StopIteration|GeneratorExit)$"
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\[[0-9;?]*$")
# ECC-Tools prefix: [<MODULE> <yyyymmdd> <hh:mm:ss> <id> <file:line> <Level> <func>]
_GLOG = r"^\[[A-Za-z]+ \d{8} [\d:.]+ \S+ \S+ "

_CRASH_RE = re.compile(
    r"\bSIG(?:SEGV|ABRT|BUS|FPE|ILL|KILL)\b|Segmentation fault|core dumped|^terminate called"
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


_MARK_BYTES = 4096


class LogMark(NamedTuple):
    """Where a step log ended before an attempt.

    Some tools append to the log of the attempt before, others overwrite it.
    """

    size: int
    mtime_ns: int
    #: The last bytes before the mark; they are still there after an append.
    tail: bytes

    @classmethod
    def take(cls, log_file: str | os.PathLike | None) -> "LogMark | None":
        if not log_file:
            return None
        try:
            with open(log_file, "rb") as handle:
                stat = os.fstat(handle.fileno())
                length = min(stat.st_size, _MARK_BYTES)
                handle.seek(stat.st_size - length)
                return cls(stat.st_size, stat.st_mtime_ns, handle.read(length))
        except OSError:
            return None

    def offset_in(self, handle: BinaryIO, stat: os.stat_result) -> int:
        """Start after the mark for an untouched or appended log, at zero for a rewrite."""
        if stat.st_size == self.size and stat.st_mtime_ns == self.mtime_ns:
            return self.size
        # An append can update mtime before the new bytes become visible.
        if stat.st_size >= self.size:
            handle.seek(self.size - len(self.tail))
            if handle.read(len(self.tail)) == self.tail:
                return self.size
        return 0


def read_log_tail_since(
    log_file: str | os.PathLike | None, since: LogMark | None, max_bytes: int = 8192
) -> tuple[list[str], tuple[int, int] | None]:
    """Non-empty lines in the bounded tail of this attempt, and the log's size and mtime."""
    if not log_file:
        return [], None
    try:
        with open(log_file, "rb") as handle:
            stat = os.fstat(handle.fileno())
            offset = since.offset_in(handle, stat) if since else 0
            if offset == stat.st_size:
                return [], None
            start = max(offset, stat.st_size - max_bytes)
            handle.seek(start)
            tail = handle.read(stat.st_size - start).decode("utf-8", errors="replace")
    except OSError:
        return [], None
    if not tail.endswith(("\n", "\r")):
        tail = tail.rpartition("\n")[0]
    lines = [line for text in tail.splitlines() if (line := strip_ansi(text).strip())]
    return lines, (stat.st_size, stat.st_mtime_ns)


def read_log_lines(
    log_file: str | os.PathLike | None, since: LogMark | None = None
) -> list[str] | None:
    """The lines of a step log, those written before *since* blanked; None without a log.

    Blanked lines keep the numbers of the lines after them.
    """
    if not log_file:
        return None
    try:
        with open(log_file, "rb") as handle:
            offset = since.offset_in(handle, os.fstat(handle.fileno())) if since else 0
            handle.seek(0)
            before = handle.read(offset).decode("utf-8", errors="replace")
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    earlier = len(before.splitlines())
    if lines and before and not before.endswith(("\n", "\r")):
        earlier -= 1
    return [""] * earlier + lines


#: Lines that may separate the errors a tool stopped on from each other and from
#: the end of its log (a traceback, a closing report).
CLOSING_GAP = 30
#: An error message repeated this often did not stop the tool.
REPEATED_ERROR = 10

# A word with anything but letters in it: a pin, path or number, not the message.
_ARGUMENT_RE = re.compile(r"\S*[^A-Za-z\s:!,.'\"`()]\S*")


class LogErrors(NamedTuple):
    """The error and crash lines of a log, by what they say about its end."""

    #: The last errors of the log, in log order, when the log ends with them.
    closing: list[LeveledLine]
    #: Errors the tool went on after, without the repeated messages.
    earlier: list[LeveledLine]
    #: Every line of ``closing`` is a message the log repeats.
    repeated: bool = False


def log_errors(leveled: Iterable[LeveledLine], line_count: int) -> LogErrors:
    """Split a log's errors into those it ends with and those the tool went on after.

    Tools print errors they recover from (a Sizer run that succeeds can print
    thousands), so only an error the log ends with says why the tool stopped.
    """
    errors = [line for line in leveled if line.level is not LineLevel.WARNING]
    counts = Counter(_message_shape(line.text) for line in errors)
    single = [line for line in errors if counts[_message_shape(line.text)] < REPEATED_ERROR]
    closing = _closing(single, line_count)
    if closing:
        first = closing[0].line_no
        return LogErrors(closing, [line for line in single if line.line_no < first])
    closing = _closing(errors, line_count)
    return LogErrors(closing, single, repeated=bool(closing))


def _closing(errors: Sequence[LeveledLine], line_count: int) -> list[LeveledLine]:
    """The errors at the end of the log with at most CLOSING_GAP lines between them."""
    closing: list[LeveledLine] = []
    following = line_count + 1
    for line in reversed(errors):
        if following - line.line_no > CLOSING_GAP:
            break
        closing.append(line)
        following = line.line_no
    return closing[::-1]


def _message_shape(text: str) -> str:
    """The message without its arguments: the same for every pin or net it names."""
    return _ARGUMENT_RE.sub("#", text)


# DreamPlace global placement:
# "iteration  600, (...), Obj ..., HPWL 2.07E+06, Overflow 9.8E-01, ..."
_PLACEMENT_ITERATION = re.compile(
    r"\biteration\s+(\d+),.*?\bHPWL ([-+.\dEe]+),\s*Overflow ([-+.\dEe]+)"
)
_CORNER_PROGRESS = re.compile(r"\[progress\]\s+corners\s+(\d+)/(\d+)\s+completed\b")


def progress_fields(line: str) -> dict[str, int | float] | None:
    """How far a tool is, read from one of its progress lines; None for other lines."""
    text = strip_ansi(line)
    if match := _CORNER_PROGRESS.search(text):
        return {"completed_corners": int(match[1]), "total_corners": int(match[2])}
    match = _PLACEMENT_ITERATION.search(text)
    if match is None:
        return None
    return {
        "iteration": int(match.group(1)),
        "hpwl": float(match.group(2)),
        "overflow": float(match.group(3)),
    }
