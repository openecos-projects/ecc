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
EXECUTION_ERROR = "EXECUTION_ERROR"
REASONS = (
    NO_HANDLER,
    EMPTY_MATCH,
    PARSE_ERROR,
    OPTION_UNSUPPORTED,
    EXECUTION_ERROR,
)

#: Why a command's outcome could not be established. Set only for UNKNOWN.
SAME_LINE_AMBIGUITY = "SAME_LINE_AMBIGUITY"
POSSIBLE_EARLY_STOP = "POSSIBLE_EARLY_STOP"
NESTED_SOURCE = "NESTED_SOURCE"
CONTROL_FLOW = "CONTROL_FLOW"
PARSE_ERROR_UNCERTAINTY = "PARSE_ERROR"
UNCERTAINTIES = (
    SAME_LINE_AMBIGUITY,
    POSSIBLE_EARLY_STOP,
    NESTED_SOURCE,
    CONTROL_FLOW,
    PARSE_ERROR_UNCERTAINTY,
)

#: Whether a captured list can be published as command-level evidence.
ATTRIBUTION_PROVEN = "PROVEN"
ATTRIBUTION_UNATTRIBUTED = "UNATTRIBUTED"
ATTRIBUTION_NOT_APPLICABLE = "NOT_APPLICABLE"
ATTRIBUTIONS = (
    ATTRIBUTION_PROVEN,
    ATTRIBUTION_UNATTRIBUTED,
    ATTRIBUTION_NOT_APPLICABLE,
)

APPLIED_STATUSES = (APPLIED, REJECTED, NOT_EXECUTED, UNKNOWN)
APPLIED_SCOPES = (
    "OBJECTS",
    "DESIGN_WIDE",
    "CLOCK_DEFINITION",
    "CLOCK_RELATION",
    "PATH_PREDICATE",
    "TRANSITIVE_CLOSURE",
    "NONE",
    "UNBOUNDED_MUTATION",
)

#: The only evaluation mode fidelity may run under (plan §4.1).
NORMAL_MODE = "normal"


@dataclass(frozen=True)
class ParsedOption:
    """One option, switch or positional argument accepted by iSTA's parser."""

    name: str
    value: str
    is_switch: bool


@dataclass(frozen=True)
class SelectorResolution:
    """What one selector expression actually resolved to."""

    selector_expr: str
    resolved_objects: tuple[str, ...]
    resolved_count: int | None
    attribution: str


@dataclass(frozen=True)
class AppliedObject:
    """A typed retained-model object written or erased by a command."""

    type: str
    name: str
    role: str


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
    options_parsed: tuple[ParsedOption, ...]
    selector_exprs: tuple[str, ...]
    selector_resolutions: tuple[SelectorResolution, ...]
    resolved_objects: tuple[str, ...]
    resolution_attribution: str
    applied_to: tuple[AppliedObject, ...]
    applied_to_attribution: str
    applied_to_scope: str
    applied_to_wildcards: tuple[str, ...]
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

    enabled: bool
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

    enabled = parsed.get("enabled")
    if not isinstance(enabled, bool) or not enabled:
        raise ValueError("execution trace must be captured with tracing enabled")
    raw_records = parsed.get("records")
    if not isinstance(raw_records, list):
        raise ValueError("execution trace must carry a records list")

    records: list[TraceRecord] = []
    for index, raw_record in enumerate(raw_records):
        if not isinstance(raw_record, dict):
            raise ValueError(f"trace record {index} must be a JSON object")
        count = raw_record.get("resolved_count")
        status = _text(raw_record, "execution_status", index)
        reason = _text(raw_record, "reason", index)
        uncertainty = _text(raw_record, "uncertainty", index)
        resolution_attribution = _text(raw_record, "resolution_attribution", index)
        applied_to_attribution = _text(raw_record, "applied_to_attribution", index)
        applied_to_scope = _text(raw_record, "applied_to_scope", index)
        selector_exprs = _text_list(raw_record, "selector_exprs", index)
        resolved_objects = _text_list(raw_record, "resolved_objects", index)
        applied_to_wildcards = _text_list(raw_record, "applied_to_wildcards", index)
        options = _parsed_options(raw_record, index)
        resolutions = _selector_resolutions(raw_record, selector_exprs, index)
        applied_to = _applied_objects(raw_record, index)
        if status not in APPLIED_STATUSES:
            raise ValueError(f"trace record {index} has unknown execution_status {status!r}")
        if reason and reason not in REASONS:
            raise ValueError(f"trace record {index} has unknown reason {reason!r}")
        if uncertainty and uncertainty not in UNCERTAINTIES:
            raise ValueError(f"trace record {index} has unknown uncertainty {uncertainty!r}")
        if resolution_attribution not in ATTRIBUTIONS:
            raise ValueError(
                f"trace record {index} has unknown resolution_attribution "
                f"{resolution_attribution!r}"
            )
        if applied_to_attribution not in ATTRIBUTIONS:
            raise ValueError(
                f"trace record {index} has unknown applied_to_attribution "
                f"{applied_to_attribution!r}"
            )
        if applied_to_scope and applied_to_scope not in APPLIED_SCOPES:
            raise ValueError(
                f"trace record {index} has unknown applied_to_scope {applied_to_scope!r}"
            )
        _validate_selector_attribution(
            index,
            resolution_attribution,
            selector_exprs,
            resolutions,
            resolved_objects,
            None if count is None else _non_negative(count, index),
        )
        _validate_applied_attribution(
            index, applied_to_attribution, applied_to_scope, applied_to_wildcards, applied_to
        )
        records.append(
            TraceRecord(
                ordinal=_integer(raw_record, "ordinal", index),
                source_offset=_integer(raw_record, "source_offset", index),
                source_file=_text(raw_record, "source_file", index),
                line=_integer(raw_record, "line", index),
                command=_text(raw_record, "command", index),
                raw=_text(raw_record, "raw", index),
                options_parsed=options,
                selector_exprs=selector_exprs,
                selector_resolutions=resolutions,
                resolved_objects=resolved_objects,
                resolution_attribution=resolution_attribution,
                applied_to=applied_to,
                applied_to_attribution=applied_to_attribution,
                applied_to_scope=applied_to_scope,
                applied_to_wildcards=applied_to_wildcards,
                execution_status=status,
                reason=reason,
                uncertainty=uncertainty,
                error=_text(raw_record, "error", index),
                resolved_count=None if count is None else _non_negative(count, index),
            )
        )

    aborted = parsed.get("aborted")
    if not isinstance(aborted, bool):
        raise ValueError("execution trace must carry a boolean aborted flag")
    return ExecutionTrace(enabled=enabled, mode=mode, aborted=aborted, records=tuple(records))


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


def _non_negative(value: Json, index: int, field: str = "resolved_count") -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"trace record {index} {field} must be a non-negative integer")
    return value


def _text_list(record: dict[str, Json], key: str, index: int) -> tuple[str, ...]:
    value = record.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"trace record {index} field {key!r} must be a list of strings")
    return tuple(str(item) for item in value)


def _object_string_fields(
    value: Json, index: int, key: str, fields: tuple[str, ...]
) -> tuple[str, ...]:
    object_value = _object_fields(value, index, key, fields)
    for field in fields:
        if not isinstance(object_value[field], str):
            raise ValueError(f"trace record {index} {key} field {field!r} must be a string")
    return tuple(str(object_value[field]) for field in fields)


def _object_fields(value: Json, index: int, key: str, fields: tuple[str, ...]) -> dict[str, Json]:
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError(f"trace record {index} {key} must contain exactly {fields!r}")
    return value


def _parsed_options(record: dict[str, Json], index: int) -> tuple[ParsedOption, ...]:
    value = record.get("options_parsed")
    if not isinstance(value, list):
        raise ValueError(f"trace record {index} field 'options_parsed' must be a list")
    parsed: list[ParsedOption] = []
    for position, item in enumerate(value):
        option = _object_fields(
            item, index, f"options_parsed[{position}]", ("name", "value", "is_switch")
        )
        is_switch = option["is_switch"]
        if not isinstance(option["name"], str) or not isinstance(option["value"], str):
            raise ValueError(f"trace record {index} parsed option names and values must be strings")
        if not isinstance(is_switch, bool):
            raise ValueError(f"trace record {index} parsed option is_switch must be boolean")
        parsed.append(ParsedOption(option["name"], option["value"], is_switch))
    return tuple(parsed)


def _selector_resolutions(
    record: dict[str, Json], selector_exprs: tuple[str, ...], index: int
) -> tuple[SelectorResolution, ...]:
    value = record.get("selector_resolutions")
    if not isinstance(value, list):
        raise ValueError(f"trace record {index} field 'selector_resolutions' must be a list")
    if len(value) != len(selector_exprs):
        raise ValueError(
            f"trace record {index} has {len(selector_exprs)} selector expressions but "
            f"{len(value)} resolution rows"
        )
    parsed: list[SelectorResolution] = []
    for position, item in enumerate(value):
        row = _object_fields(
            item,
            index,
            f"selector_resolutions[{position}]",
            ("selector_expr", "resolved_objects", "resolved_count", "attribution"),
        )
        selector_expr = row["selector_expr"]
        attribution = row["attribution"]
        if not isinstance(attribution, str):
            raise ValueError(
                f"trace record {index} resolution row {position} attribution must be a string"
            )
        if not isinstance(selector_expr, str) or selector_expr != selector_exprs[position]:
            raise ValueError(
                f"trace record {index} resolution row {position} has the wrong selector_expr"
            )
        if attribution not in ATTRIBUTIONS:
            raise ValueError(
                f"trace record {index} resolution row {position} has unknown attribution "
                f"{attribution!r}"
            )
        objects = row["resolved_objects"]
        if not isinstance(objects, list) or not all(isinstance(item, str) for item in objects):
            raise ValueError(
                f"trace record {index} resolution row {position} resolved_objects must be strings"
            )
        count = row["resolved_count"]
        if count is not None:
            count = _non_negative(count, index, f"selector_resolutions[{position}].resolved_count")
        parsed.append(
            SelectorResolution(
                selector_expr, tuple(str(item) for item in objects), count, attribution
            )
        )
    return tuple(parsed)


def _applied_objects(record: dict[str, Json], index: int) -> tuple[AppliedObject, ...]:
    value = record.get("applied_to")
    if not isinstance(value, list):
        raise ValueError(f"trace record {index} field 'applied_to' must be a list")
    parsed: list[AppliedObject] = []
    for position, item in enumerate(value):
        object_value = _object_fields(
            item, index, f"applied_to[{position}]", ("type", "name", "role")
        )
        if not all(
            isinstance(object_value[key], str) and object_value[key]
            for key in ("type", "name", "role")
        ):
            raise ValueError(
                f"trace record {index} applied_to[{position}] fields must be non-empty strings"
            )
        type_name, name, role = _object_string_fields(
            item, index, f"applied_to[{position}]", ("type", "name", "role")
        )
        if not type_name or not name or not role:
            raise ValueError(
                f"trace record {index} applied_to[{position}] fields must be non-empty strings"
            )
        parsed.append(AppliedObject(type_name, name, role))
    return tuple(parsed)


def _validate_selector_attribution(
    index: int,
    attribution: str,
    selector_exprs: tuple[str, ...],
    resolutions: tuple[SelectorResolution, ...],
    resolved_objects: tuple[str, ...],
    resolved_count: int | None,
) -> None:
    if attribution == ATTRIBUTION_NOT_APPLICABLE:
        if selector_exprs or resolutions or resolved_objects or resolved_count is not None:
            raise ValueError(
                f"trace record {index} marked NOT_APPLICABLE but carries selector evidence"
            )
        return
    if attribution == ATTRIBUTION_UNATTRIBUTED:
        if resolved_objects:
            raise ValueError(f"trace record {index} is UNATTRIBUTED but publishes resolved_objects")
        return
    if not selector_exprs:
        raise ValueError(f"trace record {index} is PROVEN but has no selector expression")
    if any(row.attribution != ATTRIBUTION_PROVEN for row in resolutions):
        raise ValueError(f"trace record {index} is PROVEN but contains an unproven selector row")
    expected_objects = tuple(
        object_name for row in resolutions for object_name in row.resolved_objects
    )
    if resolved_objects != expected_objects:
        raise ValueError(f"trace record {index} resolved_objects does not match its selector rows")
    if any(row.resolved_count != len(row.resolved_objects) for row in resolutions):
        raise ValueError(f"trace record {index} selector row count does not match its objects")
    if resolved_count != len(expected_objects):
        raise ValueError(f"trace record {index} resolved_count must count the resolved objects")


def _validate_applied_attribution(
    index: int,
    attribution: str,
    scope: str,
    wildcards: tuple[str, ...],
    applied_to: tuple[AppliedObject, ...],
) -> None:
    if attribution == ATTRIBUTION_NOT_APPLICABLE:
        if applied_to or scope or wildcards:
            raise ValueError(
                f"trace record {index} marked applied_to NOT_APPLICABLE but carries evidence"
            )
        return
    if attribution == ATTRIBUTION_UNATTRIBUTED:
        if applied_to:
            raise ValueError(
                f"trace record {index} is applied_to UNATTRIBUTED but publishes objects"
            )
        if scope == "UNBOUNDED_MUTATION":
            return
        if scope:
            raise ValueError(
                f"trace record {index} UNATTRIBUTED applied_to must be empty or UNBOUNDED_MUTATION"
            )
        return
    if not scope:
        raise ValueError(f"trace record {index} is applied_to PROVEN but has no scope")
    if scope == "PATH_PREDICATE":
        invalid = set(wildcards) - {"from", "to"}
        if invalid or len(wildcards) != len(set(wildcards)):
            raise ValueError(f"trace record {index} has invalid path wildcards {wildcards!r}")
    elif wildcards:
        raise ValueError(f"trace record {index} has path wildcards outside PATH_PREDICATE")
    if scope == "NONE" and applied_to:
        raise ValueError(f"trace record {index} scope NONE cannot carry applied objects")


def _text(record: dict[str, Json], key: str, index: int) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise ValueError(f"trace record {index} field {key!r} must be a string")
    return value
