"""The SDC fidelity harness: golden matrix and verdict classes.

Two layers, deliberately separate.

**The golden matrix** compares the hand-written oracles in
:mod:`test.tools.ecc.sdc_fidelity_matrix` against evidence captured from a real
iSTA run over the GCD fixture (``fixtures/sdc_fidelity/``). Those captures are
what iSTA *did* and *kept*; they are observations, never oracles. Regenerating
them needs the ICS55 PDK and is how a change in iSTA's behaviour surfaces.

**The verdict classes** are driven separately, by feeding the comparator
deliberately altered evidence. A matrix that only ever sees preserved constraints
proves nothing about the classes that matter - ``LOST``, ``CHANGED``,
``NORMALIZED``, ``NOT_CHECKED`` - so each is provoked on purpose.

Expectations marked as defects in the matrix are required truth that iSTA does
not currently meet (plan §2.5). They are asserted to still fail, so the day iSTA
fixes the retention wipe this test asks for the marker to be removed.
"""

import json
from pathlib import Path

import pytest

from chipcompiler.data.timing.compare import compare_documents
from chipcompiler.data.timing.oracle import (
    LOST,
    NOT_CHECKED,
    PRESERVED,
    UNSUPPORTED,
    VERDICTS,
    Expectation,
    Fact,
    Oracle,
    matching,
)
from chipcompiler.data.timing.trace import EMPTY_MATCH, NO_HANDLER, REJECTED
from test.tools.ecc.sdc_fidelity_matrix import MATRIX, Case

EVIDENCE = Path(__file__).parent / "fixtures" / "sdc_fidelity"


def _evidence(case: Case) -> tuple[str, str]:
    return (
        (EVIDENCE / f"{case.name}.trace.json").read_text(encoding="utf-8"),
        (EVIDENCE / f"{case.name}.model.json").read_text(encoding="utf-8"),
    )


def _trace_document(records: list[dict], *, aborted: bool = False) -> str:
    return json.dumps({"mode": "normal", "aborted": aborted, "records": records})


def _record(line: int, command: str, status: str, reason: str = "", error: str = "") -> dict:
    return {
        "line": line,
        "command": command,
        "raw": command,
        "execution_status": status,
        "reason": reason,
        "error": error,
        "resolved_count": None,
    }


def test_golden_matrix_meets_its_oracles():
    """Every fixture's verdicts must be what the hand-written oracle requires."""
    for case in MATRIX:
        findings = compare_documents(*_evidence(case), case.oracle)
        for expectation, finding in zip(case.oracle.expectations, findings, strict=True):
            problem = finding.differs_from(expectation)
            if expectation.id in case.defects:
                assert finding.verdict == case.defects[expectation.id], (
                    f"{case.name}/{expectation.id} is a known defect recorded as "
                    f"{case.defects[expectation.id]}, got {finding.verdict} ({finding.detail})"
                )
                assert problem, (
                    f"{case.name}/{expectation.id} is marked as a known defect but now meets "
                    f"its oracle; remove the marker"
                )
            else:
                assert not problem, f"{case.name}/{expectation.id}: {problem}"


def test_matrix_exercises_the_detectable_classes():
    """The matrix itself must reach PRESERVED, LOST and UNSUPPORTED on real evidence.

    ``CHANGED``, ``NORMALIZED`` and ``NOT_CHECKED`` cannot appear in captured
    evidence without a fault, so they are provoked in
    :func:`test_all_verdict_classes_are_reached`.
    """
    reached = {
        finding.verdict
        for case in MATRIX
        for finding in compare_documents(*_evidence(case), case.oracle)
    }
    assert {PRESERVED, LOST, UNSUPPORTED} <= reached


def test_an_absent_constraint_is_lost_not_preserved():
    """A command the trace calls APPLIED is still LOST when the model dropped it.

    This is the retention wipe (plan §2.5): ``readSdc`` clears the retained model
    when any command fails, so believing the trace would report the earlier
    constraints as preserved.
    """
    trace, model = _evidence(MATRIX[-1])
    oracle = Oracle(
        fixture="wipe",
        expectations=(
            Expectation(
                id="clock",
                line=1,
                command="create_clock",
                verdict=LOST,
                facts=(Fact(("clocks", "clk", "period"), 20.0),),
            ),
        ),
    )
    finding = compare_documents(trace, model, oracle)[0]
    assert finding.execution_status == "APPLIED"
    assert finding.verdict == LOST


def test_all_verdict_classes_are_reached():
    """Provoke every verdict class and prove the comparator names it exactly.

    A harness that only ever sees healthy constraints cannot be trusted on the
    ones that matter, so each class is constructed here and must be reached -
    never a neighbouring class.
    """
    _, clock_model = _evidence(MATRIX[0])
    _, group_model = _evidence(MATRIX[2])
    trace = _trace_document([_record(1, "create_clock", "APPLIED")])

    def clock_oracle(value: float, *, equivalent: tuple = ()) -> Oracle:
        return Oracle(
            fixture="probe",
            expectations=(
                Expectation(
                    id="clock",
                    line=1,
                    command="create_clock",
                    verdict=PRESERVED,
                    facts=(Fact(("clocks", "clk", "period"), value, equivalent),),
                ),
            ),
        )

    def verdict_of(document: dict, oracle: Oracle) -> str:
        return compare_documents(trace, json.dumps(document), oracle)[0].verdict

    reached = set()

    # PRESERVED: the retained value is what the oracle says.
    reached.add(verdict_of(json.loads(clock_model), clock_oracle(20.0)))

    # CHANGED: a different value is a semantic change and must never be
    # reported as normalisation (plan §4.4).
    changed = json.loads(clock_model)
    changed["clocks"]["clk"]["period"] = 25.0
    reached.add(verdict_of(changed, clock_oracle(20.0)))

    # NORMALIZED: the same meaning in another form - here the two clock groups
    # listed the other way round. The oracle accepts that rendering explicitly.
    reordered = json.loads(group_model)
    reordered["clock_groups"][0]["groups"] = [["ref_clk"], ["clk"]]
    groups = Oracle(
        fixture="probe",
        expectations=(
            Expectation(
                id="groups",
                line=1,
                command="create_clock",
                verdict=PRESERVED,
                facts=(
                    Fact(
                        ("clock_groups", matching(type="asynchronous"), "groups"),
                        [["clk"], ["ref_clk"]],
                        equivalent=([["ref_clk"], ["clk"]],),
                    ),
                ),
            ),
        ),
    )
    reached.add(verdict_of(reordered, groups))

    # LOST: understood and applied, then dropped from the model.
    lost = json.loads(clock_model)
    del lost["clocks"]["clk"]
    reached.add(verdict_of(lost, clock_oracle(20.0)))

    # UNSUPPORTED: iSTA could not apply the command at all.
    unsupported = Oracle(
        fixture="probe",
        expectations=(
            Expectation(
                id="unknown",
                line=1,
                command="unknown_sdc_command",
                verdict=UNSUPPORTED,
                execution_status=REJECTED,
                reason=NO_HANDLER,
            ),
        ),
    )
    reached.add(
        compare_documents(
            _trace_document(
                [_record(1, "unknown_sdc_command", "REJECTED", NO_HANDLER, "invalid command name")]
            ),
            clock_model,
            unsupported,
        )[0].verdict
    )

    # NOT_CHECKED: the selectors matched nothing, so there is nothing to compare.
    empty = Oracle(
        fixture="probe",
        expectations=(
            Expectation(
                id="empty",
                line=1,
                command="set_input_delay",
                verdict=NOT_CHECKED,
                execution_status=REJECTED,
                reason=EMPTY_MATCH,
            ),
        ),
    )
    reached.add(
        compare_documents(
            _trace_document(
                [
                    _record(
                        1,
                        "set_input_delay",
                        "REJECTED",
                        EMPTY_MATCH,
                        "constraint requires a non-empty pin or port collection",
                    )
                ],
                aborted=True,
            ),
            clock_model,
            empty,
        )[0].verdict
    )

    assert reached == set(VERDICTS)


@pytest.mark.parametrize("case", MATRIX, ids=lambda case: case.name)
def test_case_declares_its_defects(case: Case):
    """A defect marker must name an expectation that exists in the case."""
    known = {expectation.id for expectation in case.oracle.expectations}
    assert set(case.defects) <= known
