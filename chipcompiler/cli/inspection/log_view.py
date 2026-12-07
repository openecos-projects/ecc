import enum
import re
import sys

from chipcompiler.cli.rendering.pretty import (
    BLUE,
    BOLD,
    CYAN,
    DIM,
    RED,
    RESET,
    YELLOW,
    _render_failure,
    style,
)
from chipcompiler.cli.rendering.render import _plain_value, render_plain
from chipcompiler.utility.tool_log import EXCEPTION_RE, TRACEBACK_HEADER, LineLevel, line_level


# TODO: Move tool-specific log parsing/rendering workarounds into ecc-tools and
# ecc-dreamplace once those tools expose structured log levels or diagnostics.
class LineKind(enum.Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    TRACEBACK = "traceback"
    SECTION = "section"
    PLAIN = "plain"


_INFO_RE = re.compile(r"^(?:INFO(?:\s*:|\s*\]|:root:)|\[INFO\s*\])")
_SECTION_RE = re.compile(r"^[-=]{3,}$")


def classify_line(line: str, *, in_traceback: bool = False) -> LineKind:
    """Kind of one log line; errors and warnings as ``chipcompiler.utility.tool_log`` sees them."""
    if line.strip() == TRACEBACK_HEADER:
        return LineKind.TRACEBACK
    if in_traceback:
        stripped = line.strip()
        if not stripped:
            return LineKind.PLAIN
        if line.startswith("  ") or line.startswith("\t"):
            return LineKind.TRACEBACK
        if EXCEPTION_RE.match(stripped):
            return LineKind.ERROR
    elif _SECTION_RE.match(line.strip()):
        return LineKind.SECTION
    elif _INFO_RE.match(line):
        return LineKind.INFO
    level = line_level(line)
    if level is LineLevel.WARNING:
        return LineKind.WARNING
    if level is not None:
        return LineKind.ERROR
    return LineKind.PLAIN


class LogLine:
    __slots__ = ("line_no", "kind", "text")

    def __init__(self, line_no: int, kind: LineKind, text: str):
        self.line_no = line_no
        self.kind = kind
        self.text = text

    def __eq__(self, other):
        if not isinstance(other, LogLine):
            return NotImplemented
        return (self.line_no, self.kind, self.text) == (other.line_no, other.kind, other.text)

    def __repr__(self):
        return f"LogLine({self.line_no!r}, {self.kind!r}, {self.text!r})"


def annotate_log_lines(lines: list[str]) -> list[LogLine]:
    result = []
    in_traceback = False
    for i, text in enumerate(lines):
        kind = classify_line(text, in_traceback=in_traceback)
        if kind == LineKind.TRACEBACK and text.strip() == TRACEBACK_HEADER:
            in_traceback = True
        elif in_traceback and kind != LineKind.TRACEBACK and text.strip():
            # The exception line, or any other unindented line, ends it.
            in_traceback = False
        result.append(LogLine(line_no=i + 1, kind=kind, text=text))
    return result


def build_log_records(
    step: str,
    source: str,
    lines: list[str],
    inspect_cmd: str,
) -> list[dict]:
    annotated = annotate_log_lines(lines)
    records = []
    for ll in annotated:
        records.append(
            {
                "step": step,
                "source": source,
                "line_no": ll.line_no,
                "kind": ll.kind.value,
                "line": ll.text,
                "inspect_cmd": inspect_cmd,
            }
        )
    return records


#: ``ecc log STEP --errors`` keeps this many of the last matching lines by default.
DEFAULT_ERROR_LINES = 50


def error_lines(records: list[dict], limit: int | None) -> list[dict]:
    """The error and warning records of a log, the last *limit* of them."""
    matches = [
        record
        for record in records
        if record["kind"] in (LineKind.ERROR.value, LineKind.WARNING.value)
    ]
    return matches[-(limit or DEFAULT_ERROR_LINES) :]


# --- Pretty rendering ---

_KIND_LABEL = {
    LineKind.ERROR: "error",
    LineKind.WARNING: "warn ",
    LineKind.INFO: "info ",
    LineKind.TRACEBACK: "trace",
    LineKind.SECTION: "-----",
    LineKind.PLAIN: "     ",
}

_KIND_COLOR = {
    LineKind.ERROR: RED,
    LineKind.WARNING: YELLOW,
    LineKind.TRACEBACK: YELLOW,
    LineKind.INFO: BLUE,
    LineKind.SECTION: CYAN,
}


def render_log_pretty(
    step: str,
    source: str,
    lines: list[str],
    inspect_cmd: str,
    file=None,
    *,
    color: bool = True,
) -> None:
    target = file or sys.stdout
    annotated = annotate_log_lines(lines)

    log_tag = style("[log]", BOLD, enabled=color)
    source_label = f"  {style('source:', DIM, enabled=color)}" if color else "  source:"
    target.write(f"{log_tag} step={step}\n")
    target.write(f"{source_label} {source}\n")

    for ll in annotated:
        label = _KIND_LABEL[ll.kind]
        if color and ll.kind in _KIND_COLOR:
            code = _KIND_COLOR[ll.kind]
            if ll.kind == LineKind.ERROR:
                target.write(f"  {code}{label} {ll.text}{RESET}\n")
            else:
                target.write(f"  {code}{label}{RESET} {ll.text}\n")
        else:
            target.write(f"  {label} {ll.text}\n")

    inspect_label = f"  {style('inspect:', DIM, enabled=color)}" if color else "  inspect:"
    target.write(f"{inspect_label} {inspect_cmd}\n")


def render_log_matches_pretty(records: list[dict], file=None, *, color: bool = True) -> None:
    """``ecc log STEP --errors``: the recorded reason of a failed step, then the
    matching lines with their line numbers."""
    target = file or sys.stdout
    first = records[0]
    target.write(
        f"{style('[log]', BOLD, enabled=color)} step={first['step']} errors and warnings\n"
    )
    lines = [record for record in records if "line_no" in record]
    for record in records:
        if "line_no" not in record:
            _render_failure(target, record, color, indent="  ")
    width = max((len(str(record["line_no"])) for record in lines), default=0)
    source = None
    for record in lines:
        if record["source"] != source:
            source = record["source"]
            target.write(f"  {style('source:', DIM, enabled=color)} {source}\n")
        kind = LineKind(record["kind"])
        label = _KIND_LABEL[kind]
        if color and kind in _KIND_COLOR:
            label = f"{_KIND_COLOR[kind]}{label}{RESET}"
        target.write(f"  {str(record['line_no']).rjust(width)} {label} {record['line']}\n")
    target.write(f"  {style('inspect:', DIM, enabled=color)} {first['inspect_cmd']}\n")


def render_events_pretty(records: list[dict], file=None, *, color: bool = True) -> None:
    """``ecc log --events``: one line per event."""
    target = file or sys.stdout
    target.write(f"{style('[events]', BOLD, enabled=color)} {records[0]['source']}\n")
    colors = {"warning": YELLOW, "error": RED}
    for record in records:
        level = str(record.get("level", ""))
        label = f"{level:<7}"
        if color and level in colors:
            label = f"{colors[level]}{label}{RESET}"
        clock = str(record.get("time", ""))[11:19]
        target.write(
            f"  {clock} {label} {record.get('event', ''):<16} {record.get('message', '')}\n"
        )


def _render_plain_record(rec, target):
    parts = []
    for key in ("step", "source", "line_no", "kind", "line", "inspect_cmd"):
        parts.append(f"{key}={_plain_value(rec.get(key, ''))}")
    target.write(" ".join(parts) + "\n")


def render_log_plain(
    step: str,
    source: str,
    lines: list[str],
    inspect_cmd: str,
    file=None,
) -> None:
    target = file or sys.stdout
    records = build_log_records(step, source, lines, inspect_cmd)
    for rec in records:
        _render_plain_record(rec, target)


def render_log_records_plain(records, file=None) -> None:
    """Log lines in their fixed fields; any other record (a failure record) as it is."""
    target = file or sys.stdout
    for rec in records:
        if "line_no" in rec:
            _render_plain_record(rec, target)
        else:
            render_plain((rec,), file=target)


def tail_lines_for_log(path: str, max_lines: int = 10) -> list[str]:
    """Return up to max_lines non-empty sanitized lines from the end of a log file."""
    try:
        with open(path, errors="replace") as f:
            raw = f.read().splitlines()
    except OSError:
        return []

    from chipcompiler.cli.rendering.progress import sanitize_log_line

    sanitized = [sanitize_log_line(line) for line in raw]
    non_empty = [line for line in sanitized if line]
    return non_empty[-max_lines:]


def render_log_listing_pretty(
    records: list[dict],
    file=None,
    *,
    color: bool = True,
    tail_map: dict | None = None,
) -> None:
    target = file or sys.stdout

    log_tag = style("[logs]", BOLD, enabled=color)
    target.write(f"{log_tag}\n")

    for rec in records:
        step = rec.get("step", "")
        source = rec.get("source") or rec.get("log", "")
        inspect = rec.get("inspect_cmd") or rec.get("inspect", "")

        if step:
            label = f"  {style(step, CYAN, enabled=color)}" if color else f"  {step}"
        else:
            label = f"  {style('run', CYAN, enabled=color)}" if color else "  run"

        target.write(f"{label}  {source}\n")

        if tail_map and source in tail_map:
            tail_lines = tail_map[source]
            if tail_lines:
                target.write(
                    f"    {style('tail:', DIM, enabled=color)}\n" if color else "    tail:\n"
                )
                for tl in tail_lines:
                    target.write(f"      {tl}\n")

        inspect_label = f"  {style('inspect:', DIM, enabled=color)}" if color else "  inspect:"
        target.write(f"{inspect_label} {inspect}\n")


# --- Context extraction ---


def extract_error_context(lines: list[str], max_lines: int = 50) -> list:
    """Extract at most max_lines log lines around the failure anchor.

    Anchor priority: last error > last traceback > last \"failed\" > last non-empty.
    """
    if not lines:
        return []

    annotated = annotate_log_lines(lines)
    total = len(annotated)

    anchor_idx = _find_context_anchor(annotated)

    if total <= max_lines:
        return annotated

    half = max_lines // 2
    start = max(0, anchor_idx - half)
    end = min(total, start + max_lines)
    if end - start < max_lines:
        start = max(0, end - max_lines)

    return annotated[start:end]


def _find_context_anchor(annotated):
    # Priority 1: last error line
    for i in range(len(annotated) - 1, -1, -1):
        if annotated[i].kind == LineKind.ERROR:
            return i

    # Priority 2: last traceback line
    for i in range(len(annotated) - 1, -1, -1):
        if annotated[i].kind == LineKind.TRACEBACK:
            return i

    # Priority 3: last line containing "failed"
    for i in range(len(annotated) - 1, -1, -1):
        if "failed" in annotated[i].text.lower():
            return i

    # Priority 4: last non-empty line
    for i in range(len(annotated) - 1, -1, -1):
        if annotated[i].text.strip():
            return i

    return len(annotated) - 1
