"""Parse VCD and summarize a bounded waveform window for both adapters."""

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ecc_agent.mcp.registry import Arguments, ToolError

MAX_VCD_BYTES = 8 * 1024 * 1024
DEFAULT_SIGNALS = 24
DEFAULT_TRANSITIONS = 200
MAX_SIGNALS = 256
MAX_TRANSITIONS = 200_000
Change = tuple[str, int, str]
_TOKEN = re.compile(r"\S+")
_END = re.compile(r"(?<!\S)\$end(?!\S)")


@dataclass(frozen=True)
class Signal:
    code: str
    name: str
    width: int
    kind: str


def waveform_limits(args: Arguments) -> tuple[int, int]:
    if args.get("endTime", float("inf")) < args.get("startTime", 0):
        raise ToolError("endTime must be at or after startTime")
    return (
        min(args.get("maxSignals", DEFAULT_SIGNALS), MAX_SIGNALS),
        min(args.get("maxTransitions", DEFAULT_TRANSITIONS), MAX_TRANSITIONS),
    )


def summarize(
    source: str,
    timescale: str | None,
    declared: list[Signal],
    changes: Callable[[], Iterator[Change]],
    args: Arguments,
    *,
    end_time: int = 0,
    truncated: bool = False,
) -> Arguments:
    max_signals, max_transitions = waveform_limits(args)
    start = args.get("startTime", 0)
    end = args.get("endTime", float("inf"))
    patterns = args.get("signals", [])
    selected = [
        signal
        for signal in declared
        if not patterns or any(pattern in signal.name for pattern in patterns)
    ]
    # VCD aliases share a code and therefore share transitions and counts.
    counts: dict[str, Arguments] = {}
    for signal in selected:
        counts.setdefault(
            signal.code,
            {
                "xCount": 0,
                "zCount": 0,
                "firstAnomalyTime": None,
                "transitionCount": 0,
            },
        )
    for code, time, value in changes():
        end_time = max(end_time, time)
        if code not in counts or not start <= time <= end:
            continue
        counts[code]["transitionCount"] += 1
        x, z = "x" in value.lower(), "z" in value.lower()
        if x or z:
            counts[code]["xCount"] += int(x)
            counts[code]["zCount"] += int(z)
            if counts[code]["firstAnomalyTime"] is None:
                counts[code]["firstAnomalyTime"] = time
    if args.get("focusAnomalies"):
        selected.sort(key=lambda signal: counts[signal.code]["firstAnomalyTime"] is None)
    shown = selected[:max_signals]
    signals = [
        {
            "name": signal.name,
            "width": signal.width,
            "kind": signal.kind,
            **counts[signal.code],
            "transitions": [],
        }
        for signal in shown
    ]
    by_code: dict[str, list[Arguments]] = {}
    for signal, row in zip(shown, signals, strict=True):
        by_code.setdefault(signal.code, []).append(row)
    remaining = max_transitions
    if signals:
        for code, time, value in changes():
            if start <= time <= end:
                for row in by_code.get(code, ()):
                    row["transitions"].append({"time": time, "value": value})
                    remaining -= 1
                    if not remaining:
                        break
            if not remaining:
                break
    anomaly_keys = ("xCount", "zCount", "firstAnomalyTime")
    return {
        "source": source,
        "timescale": timescale,
        "timeRange": {"start": start, "end": max(start, min(end_time, end))},
        "totalSignals": len(declared),
        "signals": signals,
        "anomalies": [
            {"signal": row["name"], **{key: row[key] for key in anomaly_keys}}
            for row in signals
            if row["firstAnomalyTime"] is not None
        ],
        "truncated": truncated
        or len(shown) < len(selected)
        or any(len(row["transitions"]) < row["transitionCount"] for row in signals),
    }


def _header(text: str) -> tuple[str | None, list[Signal], int]:
    scope: list[str] = []
    signals = []
    timescale = None
    cursor = 0
    while command := _TOKEN.search(text, cursor):
        end = _END.search(text, command.end())
        if end is None:
            break
        fields = text[command.end() : end.start()].split()
        cursor = end.end()
        token = command.group()
        if token == "$timescale":
            timescale = "".join(fields) or None
        elif token == "$scope" and len(fields) >= 2:
            scope.append(fields[1])
        elif token == "$upscope" and scope:
            scope.pop()
        elif token == "$var" and len(fields) >= 4:
            kind, width, code, name = fields[:4]
            if not width.isascii() or not width.isdecimal() or len(width) > 20 or not int(width):
                raise ToolError("Invalid VCD signal width")
            signals.append(Signal(code, ".".join([*scope, name]), int(width), kind))
        elif token == "$enddefinitions":
            return timescale, signals, cursor
    raise ToolError("Invalid VCD: missing $enddefinitions")


def _changes(text: str, cursor: int) -> Iterator[Change]:
    tokens = (match.group() for match in _TOKEN.finditer(text, cursor))
    time = 0
    for token in tokens:
        kind = token[0].lower()
        if kind == "#" and token[1:].isascii() and token[1:].isdecimal() and len(token) <= 21:
            time = int(token[1:])
            yield "", time, ""
        elif kind in "01xz" and len(token) > 1:
            yield token[1:], time, kind
        elif kind in "br" and len(token) > 1:
            code = next(tokens, "")
            if code:
                yield code, time, token[1:].lower()
        elif kind == "$" and token not in {"$dumpvars", "$dumpall", "$dumpon", "$dumpoff", "$end"}:
            for extra in tokens:
                if extra == "$end":
                    break


def parse_vcd(text: str, source: str, args: Arguments, *, truncated: bool = False) -> Arguments:
    timescale, signals, cursor = _header(text)
    return summarize(
        source, timescale, signals, lambda: _changes(text, cursor), args, truncated=truncated
    )


def inspect_vcd(path: Path, source: str, args: Arguments) -> Arguments:
    if not path.is_file() or path.suffix.lower() != ".vcd":
        raise ToolError("Expected an existing .vcd file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_VCD_BYTES + 1)
    return parse_vcd(
        raw[:MAX_VCD_BYTES].decode("utf-8", errors="replace"),
        source,
        args,
        truncated=len(raw) > MAX_VCD_BYTES,
    )
