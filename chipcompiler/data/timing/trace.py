"""The two iSTA evidence channels the fidelity comparator reads.

Channel [B] is the structured execution trace - what iSTA did per command.
Channel [C] is the retained-model dump - what iSTA kept.

Both arrive as JSON documents produced natively. No Tcl is parsed here (plan
§5): iSTA is the Tcl interpreter, and re-implementing it in Python would make
this module a second, divergent implementation instead of a check.

Neither document carries a Fidelity Verdict. That third axis is computed
independently in :mod:`chipcompiler.data.timing.compare` against the hand-written
oracle, which is the only independent source (plan §1).
"""

from dataclasses import dataclass
from json import loads
from typing import TypeAlias

#: A parsed JSON document. Deliberately not ``Any``: the shape is exactly JSON.
JsonScalar: TypeAlias = str | int | float | bool | None
Json: TypeAlias = JsonScalar | list["Json"] | dict[str, "Json"]

#: Execution Status - axis 1 (plan Appendix C). UNKNOWN is not a fourth outcome
#: so much as the admission that iSTA's loader cannot show what happened: a whole
#: file is evaluated by one Tcl call, so control flow - `return`, a false branch,
#: a nested `source`, or two commands sharing a line - can hide the truth. A
#: consumer must never read UNKNOWN as APPLIED.
APPLIED = "APPLIED"
REJECTED = "REJECTED"
NOT_EXECUTED = "NOT_EXECUTED"
UNKNOWN = "UNKNOWN"

#: Reason - axis 2. Empty when the command applied.
NO_HANDLER = "NO_HANDLER"
EMPTY_MATCH = "EMPTY_MATCH"
PARSE_ERROR = "PARSE_ERROR"
OPTION_UNSUPPORTED = "OPTION_UNSUPPORTED"

#: Why a command's outcome could not be established. Set only for UNKNOWN.
SAME_LINE_AMBIGUITY = "SAME_LINE_AMBIGUITY"
POSSIBLE_EARLY_STOP = "POSSIBLE_EARLY_STOP"
NESTED_SOURCE = "NESTED_SOURCE"
PARSE_ERROR_UNCERTAINTY = "PARSE_ERROR"
UNCERTAINTIES = (
    SAME_LINE_AMBIGUITY,
    POSSIBLE_EARLY_STOP,
    NESTED_SOURCE,
    PARSE_ERROR_UNCERTAINTY,
)

#: The only evaluation mode fidelity may run under (plan §4.1).
NORMAL_MODE = "normal"


@dataclass(frozen=True)
class TraceRecord:
    """One top-level command and what iSTA did with it."""

    #: Position within its own source file, 1-based. Together with
    #: `source_offset` this identifies a command instance even when several share
    #: a line - which is exactly when a line number cannot.
    ordinal: int
    #: Byte offset of the command within its source file, 0-based.
    source_offset: int
    #: File the command was read from. A nested `source` keeps its own name here,
    #: so its line numbers stay meaningful.
    source_file: str
    line: int
    command: str
    raw: str
    execution_status: str
    reason: str
    uncertainty: str
    error: str
    #: Selector objects the command resolved, or ``None`` when never captured.
    #: A captured ``0`` is the EMPTY_MATCH fact and must not be confused with
    #: "not captured", which is why this is optional rather than defaulted.
    resolved_count: int | None


@dataclass(frozen=True)
class ExecutionTrace:
    """Channel [B] for one evaluated script."""

    mode: str
    aborted: bool
    records: tuple[TraceRecord, ...]

    def record_at(self, line: int) -> TraceRecord:
        """Return the single record executed at ``line``, or fail loudly.

        Fixtures pin each expectation to one line so an expectation can never
        land on the wrong command when a fixture repeats a command name (plan F5
        has two ``set_load`` calls). A silent first-match would let that hide a
        regression.
        """
        found = [record for record in self.records if record.line == line]
        if len(found) != 1:
            raise ValueError(f"expected exactly one command at line {line}, found {len(found)}")
        return found[0]


def load_trace(document: str) -> ExecutionTrace:
    """Parse channel [B] and reject anything but a normal-mode run.

    The evaluation mode is part of the contract (plan §4.1): the
    ``_ignore_unknown_commands`` reader skips unknown commands and continues, so
    a trace captured under it would report a different F5 outcome. An interpreter
    that never ran yields ``mode == ""`` and must fail here rather than read clean.
    """
    parsed: Json = loads(document)
    if not isinstance(parsed, dict):
        raise ValueError("execution trace must be a JSON object")
    mode = parsed.get("mode")
    if not isinstance(mode, str) or mode != NORMAL_MODE:
        raise ValueError(f"execution trace must be captured in {NORMAL_MODE!r} mode, got {mode!r}")

    raw_records = parsed.get("records")
    if not isinstance(raw_records, list):
        raise ValueError("execution trace must carry a records list")

    records: list[TraceRecord] = []
    for index, raw_record in enumerate(raw_records):
        if not isinstance(raw_record, dict):
            raise ValueError(f"trace record {index} must be a JSON object")
        count = raw_record.get("resolved_count")
        records.append(
            TraceRecord(
                ordinal=_integer(raw_record, "ordinal", index),
                source_offset=_integer(raw_record, "source_offset", index),
                source_file=_text(raw_record, "source_file", index),
                line=_integer(raw_record, "line", index),
                command=_text(raw_record, "command", index),
                raw=_text(raw_record, "raw", index),
                execution_status=_text(raw_record, "execution_status", index),
                reason=_text(raw_record, "reason", index),
                uncertainty=_text(raw_record, "uncertainty", index),
                error=_text(raw_record, "error", index),
                resolved_count=None if count is None else _positive(count, index),
            )
        )

    aborted = parsed.get("aborted")
    if not isinstance(aborted, bool):
        raise ValueError("execution trace must carry a boolean aborted flag")
    return ExecutionTrace(mode=mode, aborted=aborted, records=tuple(records))


def load_model(document: str) -> dict[str, Json]:
    """Parse channel [C], the retained constraint model."""
    parsed: Json = loads(document)
    if not isinstance(parsed, dict):
        raise ValueError("retained model must be a JSON object")
    return parsed


def _integer(record: dict[str, Json], key: str, index: int) -> int:
    value = record.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"trace record {index} field {key!r} must be an integer")
    return value


def _positive(value: Json, index: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"trace record {index} resolved_count must be a non-negative integer")
    return value


def _text(record: dict[str, Json], key: str, index: int) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise ValueError(f"trace record {index} field {key!r} must be a string")
    return value
