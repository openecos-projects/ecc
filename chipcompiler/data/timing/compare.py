"""Compare what iSTA did and kept against the hand-written oracle (plan §4.6).

This module owns the three orthogonal axes and never mixes their vocabularies:

1. **Execution Status** - read straight from the execution trace.
2. **Reason** - read straight from the execution trace.
3. **Fidelity Verdict** - computed here, from the oracle versus the retained
   model, with the trace only *explaining* an absence.

That last point is the whole purpose of the harness. A command marked ``APPLIED``
is not proof that its constraint survived: ``readSdc`` discards every constraint
when any command fails (plan §2.5), so the trace and the model disagree. Believing
the trace would call that ``PRESERVED``. Comparing the model calls it ``LOST``.

``NORMALIZED`` is kept strictly apart from ``CHANGED``: reaching an accepted
equivalent rendering is normalisation, while a different *value* is a semantic
change and is never repaired silently (plan §4.4).
"""

from dataclasses import dataclass

from chipcompiler.data.timing.oracle import (
    CHANGED,
    LOST,
    NORMALIZED,
    NOT_CHECKED,
    PRESERVED,
    UNSUPPORTED,
    Expectation,
    Match,
    Oracle,
    Path,
)
from chipcompiler.data.timing.trace import (
    EMPTY_MATCH,
    NO_HANDLER,
    REJECTED,
    ExecutionTrace,
    Json,
    TraceRecord,
    load_model,
    load_trace,
)


@dataclass(frozen=True)
class Finding:
    """The three axes as they came out for one expectation."""

    id: str
    command: str
    #: Axis 1 - what iSTA did with the command.
    execution_status: str
    #: Axis 2 - why the command was refused, empty when it applied.
    reason: str
    #: Axis 3 - computed from the oracle versus the retained model.
    verdict: str
    #: What the retained model actually held, for diagnosis.
    detail: str

    def differs_from(self, expectation: Expectation) -> str:
        """Return an empty string when this finding meets the oracle, else why not."""
        problems = []
        if self.execution_status != expectation.execution_status:
            problems.append(
                f"execution {self.execution_status}, expected {expectation.execution_status}"
            )
        if self.reason != expectation.reason:
            problems.append(
                f"reason {self.reason or 'none'}, expected {expectation.reason or 'none'}"
            )
        if self.verdict != expectation.verdict:
            problems.append(f"verdict {self.verdict}, expected {expectation.verdict}")
        return "; ".join(problems)


def compare(trace: ExecutionTrace, model: dict[str, Json], oracle: Oracle) -> tuple[Finding, ...]:
    """Produce one finding per expectation, in oracle order."""
    return tuple(
        _judge(expectation, trace.record_at(expectation.line), model)
        for expectation in oracle.expectations
    )


def compare_documents(
    trace_document: str, model_document: str, oracle: Oracle
) -> tuple[Finding, ...]:
    """Compare raw JSON documents as they arrive from ``ecc_py``."""
    return compare(load_trace(trace_document), load_model(model_document), oracle)


def _judge(expectation: Expectation, record: TraceRecord, model: dict[str, Json]) -> Finding:
    absent: list[str] = []
    altered: list[str] = []
    reformed: list[str] = []
    for fact in expectation.facts:
        candidates = [value for value in _resolve(model, fact.path) if value is not None]
        label = _path_text(fact.path)
        if not candidates:
            absent.append(label)
        elif fact.value in candidates:
            continue
        elif any(value in fact.equivalent for value in candidates):
            reformed.append(label)
        else:
            altered.append(f"{label} is {_show(candidates)}, not {fact.value!r}")

    # Order matters and is the contract: a wrong value is reported before a
    # missing one, so a constraint that is both altered and partially dropped is
    # never quietly reported as merely dropped.
    if altered:
        verdict = CHANGED
    elif reformed:
        verdict = NORMALIZED
    elif absent or not expectation.facts:
        verdict = _verdict_for_absence(record)
    else:
        verdict = PRESERVED

    detail = "; ".join(
        part
        for part in (
            "absent: " + ", ".join(absent) if absent else "",
            "changed: " + ", ".join(altered) if altered else "",
            "normalized: " + ", ".join(reformed) if reformed else "",
            "all facts present" if not (absent or altered or reformed) else "",
            f"iSTA error: {record.error}" if record.error else "",
        )
        if part
    )
    return Finding(
        id=expectation.id,
        command=record.command,
        execution_status=record.execution_status,
        reason=record.reason,
        verdict=verdict,
        detail=detail,
    )


def _verdict_for_absence(record: TraceRecord) -> str:
    """Classify a constraint the retained model does not show.

    The trace only explains *why* it is missing; it never decides that something
    is preserved. An unknown command is ``UNSUPPORTED``, an empty selector is
    ``NOT_CHECKED`` (nothing was verifiable), and everything else - including a
    command the trace calls ``APPLIED`` but the model no longer holds - is
    ``LOST``.
    """
    if record.execution_status == REJECTED and record.reason == NO_HANDLER:
        return UNSUPPORTED
    if record.execution_status == REJECTED and record.reason == EMPTY_MATCH:
        return NOT_CHECKED
    return LOST


def _resolve(document: Json, path: Path) -> list[Json]:
    """Resolve ``path`` in the retained model to every value it denotes.

    A path denotes one place when it is all keys and indices, and a *set* of
    places once a :class:`~chipcompiler.data.timing.oracle.Match` step fans out
    over a list - which is what repeatable constraints such as derates need. A
    fact then asserts that the set holds its value, so an expanded constraint
    (one command becoming several retained rows) is preserved rather than
    reported as a change.

    ``None`` means "not there": the dump emits null for an option that was never
    set, and for a fact-check null and absent are the same - the expected value
    is missing. Facts assert concrete values, so null is never an expected result.
    """
    candidates: list[Json] = [document]
    for step in path:
        following: list[Json] = []
        for current in candidates:
            if current is None:
                continue
            if isinstance(step, Match):
                if isinstance(current, list):
                    following.extend(element for element in current if step.picks(element))
            elif isinstance(step, int):
                if isinstance(current, list) and 0 <= step < len(current):
                    following.append(current[step])
            elif isinstance(current, dict):
                following.append(current.get(step))
        candidates = following
    return candidates


def _show(values: list[Json]) -> str:
    return repr(values[0]) if len(values) == 1 else f"any of {values!r}"


def _path_text(path: Path) -> str:
    return ".".join(
        f"*{dict(step.fields)!r}" if isinstance(step, Match) else str(step) for step in path
    )
