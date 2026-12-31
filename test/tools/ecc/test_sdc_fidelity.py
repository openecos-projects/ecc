"""The comparator's own behaviour: verdict classes and precedence.

These tests feed the comparator deliberately altered evidence. The golden matrix
is exercised live against real iSTA in
:mod:`test.tools.ecc.test_sdc_fidelity_live`; here the point is the *rules* -
that each verdict class is reached, never a neighbouring one, and that a drop is
never downgraded into a change.

Inputs are synthetic on purpose: a comparator rule is proved by a minimal input
that isolates it, not by a captured run that happens to exercise it.
"""

import json

import pytest

from chipcompiler.data.timing.compare import (
    compare_documents,
    retained_object_count,
)
from chipcompiler.data.timing.oracle import (
    CHANGED,
    LOAD_READY,
    LOAD_REJECTED,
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
from chipcompiler.data.timing.trace import (
    EMPTY_MATCH,
    NO_HANDLER,
    REJECTED,
    load_model,
    load_trace,
)

#: A model holding one clock and one asynchronous clock group - enough to state
#: every verdict class against a shape the retained model really uses.
MODEL = {
    "clocks": {
        "clk": {
            "period": 20.0,
            "waveform": [0.0, 10.0],
            "is_generated": False,
            "master_clock": "",
            "comment": "",
            "setup_uncertainty": 0.0,
            "hold_uncertainty": 0.0,
        }
    },
    "clock_groups": [
        {
            "name": "",
            "type": "asynchronous",
            "allow_paths": False,
            "comment": "",
            "groups": [["clk"], ["ref_clk"]],
        }
    ],
    "clock_pin_constraints": {},
    "port_constraints": {},
    "path_exceptions": [],
    "clock_uncertainty": [],
    "case_analysis": {},
    "derates": [],
    "electrical_limits": {"max_fanout": None, "port_max_fanout": {}, "limits": []},
    "units": {"time_in_ns": 1.0, "cap_in_pf": 1.0},
}


def _step(node, key):
    return node[int(key)] if isinstance(node, list) else node[key]


def _model(**changes) -> dict:
    document = json.loads(json.dumps(MODEL))
    for path, value in changes.items():
        keys = path.split(".")
        node = document
        for key in keys[:-1]:
            node = _step(node, key)
        node[int(keys[-1]) if isinstance(node, list) else keys[-1]] = value
    return document


def _cleared() -> dict:
    """A model as ``readSdc`` leaves it after a rejected load: nothing retained."""
    document = json.loads(json.dumps(MODEL))
    for key in (
        "clocks",
        "clock_groups",
        "clock_pin_constraints",
        "port_constraints",
        "path_exceptions",
        "clock_uncertainty",
        "case_analysis",
        "derates",
    ):
        document[key] = {} if isinstance(document[key], dict) else []
    document["electrical_limits"] = {"max_fanout": None, "port_max_fanout": {}, "limits": []}
    return document


def _trace(records: list[dict], *, aborted: bool = False) -> str:
    return json.dumps({"enabled": True, "mode": "normal", "aborted": aborted, "records": records})


_ORDINAL = [0]


def _record(line: int, command: str, status: str, reason: str = "", error: str = "") -> dict:
    _ORDINAL[0] += 1
    return {
        "ordinal": _ORDINAL[0],
        "source_offset": 0,
        "source_file": "<sdc>",
        "line": line,
        "command": command,
        "raw": command,
        "options_parsed": [],
        "selector_exprs": [],
        "selector_resolutions": [],
        "resolved_objects": [],
        "resolution_attribution": "NOT_APPLICABLE",
        "applied_to": [],
        "applied_to_attribution": "NOT_APPLICABLE",
        "applied_to_scope": "",
        "applied_to_wildcards": [],
        "execution_status": status,
        "reason": reason,
        "uncertainty": "",
        "error": error,
        "resolved_count": None,
    }


def test_trace_contract_rejects_stale_or_incoherent_evidence():
    """The consumer must reject stale wheels and internally contradictory traces."""
    stale = json.loads(_trace([_record(1, "c", "APPLIED")]))
    stale["records"][0].pop("selector_exprs")
    with pytest.raises(ValueError, match="selector_exprs"):
        load_trace(json.dumps(stale))

    proven = json.loads(_trace([_record(1, "c", "APPLIED")]))
    proven["records"][0]["resolution_attribution"] = "PROVEN"
    with pytest.raises(ValueError, match="PROVEN but has no selector"):
        load_trace(json.dumps(proven))

    unattributed = json.loads(_trace([_record(1, "c", "APPLIED")]))
    unattributed["records"][0]["resolution_attribution"] = "UNATTRIBUTED"
    unattributed["records"][0]["resolved_objects"] = ["clk"]
    with pytest.raises(ValueError, match="UNATTRIBUTED but publishes"):
        load_trace(json.dumps(unattributed))

    mismatch = json.loads(_trace([_record(1, "c", "APPLIED")]))
    mismatch["records"][0].update(
        {
            "resolution_attribution": "PROVEN",
            "selector_exprs": ["[get_ports clk]"],
            "selector_resolutions": [
                {
                    "selector_expr": "[get_ports clk]",
                    "resolved_objects": ["clk"],
                    "resolved_count": 1,
                    "attribution": "PROVEN",
                }
            ],
            "resolved_objects": ["wrong"],
            "resolved_count": 1,
        }
    )
    with pytest.raises(ValueError, match="does not match"):
        load_trace(json.dumps(mismatch))

    unbounded = json.loads(_trace([_record(1, "reset_path", "APPLIED")]))
    unbounded["records"][0].update(
        {
            "applied_to_attribution": "UNATTRIBUTED",
            "applied_to_scope": "UNBOUNDED_MUTATION",
        }
    )
    assert load_trace(json.dumps(unbounded)).records[0].applied_to_attribution == "UNATTRIBUTED"

    disabled = json.loads(_trace([_record(1, "c", "APPLIED")]))
    disabled["enabled"] = False
    with pytest.raises(ValueError, match="tracing enabled"):
        load_trace(json.dumps(disabled))


def _clock_oracle(value: float, *, equivalent: tuple = (), **kw) -> Oracle:
    return Oracle(
        fixture="probe",
        load_status=kw.pop("load_status", LOAD_READY),
        expectations=(
            Expectation(
                id="clock",
                line=1,
                command="create_clock",
                verdict=kw.pop("verdict", PRESERVED),
                facts=(Fact(("clocks", "clk", "period"), value, equivalent),),
                **kw,
            ),
        ),
    )


def _verdict_of(document: dict, oracle: Oracle, *, aborted: bool = False) -> str:
    return (
        compare_documents(
            _trace([_record(1, "create_clock", "APPLIED")], aborted=aborted),
            json.dumps(document),
            oracle,
        )
        .findings[0]
        .verdict
    )


def test_all_verdict_classes_are_reached():
    """Every class must be reachable, and never land on a neighbouring one.

    A harness that only ever sees healthy constraints cannot be trusted on the
    ones that matter, so each class is constructed here and asserted exactly.
    """
    reached = set()

    # PRESERVED: the retained value is what the oracle says.
    reached.add(_verdict_of(_model(), _clock_oracle(20.0)))

    # CHANGED: a different value is a semantic change and must never be
    # reported as normalisation (plan §4.4).
    reached.add(_verdict_of(_model(**{"clocks.clk.period": 25.0}), _clock_oracle(20.0)))

    # NORMALIZED: the same meaning in another form - the two clock groups listed
    # the other way round. The oracle accepts that rendering explicitly.
    reordered = _model(**{"clock_groups.0.groups": [["ref_clk"], ["clk"]]})
    groups = Oracle(
        fixture="probe",
        load_status=LOAD_READY,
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
    reached.add(_verdict_of(reordered, groups))

    # LOST: understood and applied, then dropped from the model.
    reached.add(_verdict_of(_model(**{"clocks": {}}), _clock_oracle(20.0)))

    # UNSUPPORTED: iSTA could not apply the command at all.
    unsupported = Oracle(
        fixture="probe",
        load_status=LOAD_REJECTED,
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
            _trace(
                [_record(1, "unknown_sdc_command", "REJECTED", NO_HANDLER, "invalid command name")],
                aborted=True,
            ),
            json.dumps(MODEL),
            unsupported,
        )
        .findings[0]
        .verdict
    )

    # NOT_CHECKED: the selectors matched nothing, so there is nothing to compare.
    empty = Oracle(
        fixture="probe",
        load_status=LOAD_REJECTED,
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
            _trace(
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
            json.dumps(MODEL),
            empty,
        )
        .findings[0]
        .verdict
    )

    assert reached == set(VERDICTS)


def test_a_drop_dominates_a_change():
    """When a constraint is both altered and partly gone, LOST is the headline.

    The altered values stay in the detail, so nothing is hidden - but a loss is
    never downgraded into a mere change.
    """
    document = _model(**{"clocks.clk.period": 25.0})
    oracle = Oracle(
        fixture="probe",
        load_status=LOAD_READY,
        expectations=(
            Expectation(
                id="clock",
                line=1,
                command="create_clock",
                verdict=LOST,
                facts=(
                    Fact(("clocks", "clk", "period"), 20.0),
                    Fact(("clocks", "clk", "is_generated"), value=False),
                ),
            ),
        ),
    )
    del document["clocks"]["clk"]["is_generated"]

    finding = compare_documents(
        _trace([_record(1, "create_clock", "APPLIED")]), json.dumps(document), oracle
    ).findings[0]
    assert finding.verdict == LOST
    assert "changed" in finding.detail
    assert "absent" in finding.detail


def test_a_rejected_load_is_a_load_rejection_not_a_pile_of_losses():
    """The all-or-nothing load (plan §2.5): a rejection is one result.

    iSTA's loader clears the whole constraint set when one command fails, so
    constraints that were ``APPLIED`` and are now absent are ``NOT_CHECKED`` -
    there is nothing left to compare - and the load rejection carries the meaning.
    Blaming each constraint would report a loss that is really one decision.
    """
    oracle = Oracle(
        fixture="probe",
        load_status=LOAD_REJECTED,
        expectations=(
            Expectation(
                id="clock",
                line=1,
                command="create_clock",
                verdict=NOT_CHECKED,
                facts=(Fact(("clocks", "clk", "period"), 20.0),),
            ),
            Expectation(
                id="unknown",
                line=2,
                command="unknown_sdc_command",
                verdict=UNSUPPORTED,
                execution_status=REJECTED,
                reason=NO_HANDLER,
            ),
        ),
    )
    comparison = compare_documents(
        _trace(
            [
                _record(1, "create_clock", "APPLIED"),
                _record(2, "unknown_sdc_command", "REJECTED", NO_HANDLER, "invalid command name"),
            ],
            aborted=True,
        ),
        json.dumps(_cleared()),
        oracle,
    )
    assert comparison.load == LOAD_REJECTED
    assert comparison.retained == 0
    assert [finding.verdict for finding in comparison.findings] == [NOT_CHECKED, UNSUPPORTED]
    assert LOST not in {finding.verdict for finding in comparison.findings}


def test_a_drop_inside_a_ready_load_is_still_lost():
    """The case the all-or-nothing contract does not cover.

    The load succeeded and something is still missing from the model: that is a
    real fidelity failure and must be called ``LOST``.
    """
    comparison = compare_documents(
        _trace([_record(1, "create_clock", "APPLIED")]),
        json.dumps(_model(**{"clocks": {}})),
        _clock_oracle(20.0),
    )
    assert comparison.load == LOAD_READY
    assert comparison.findings[0].verdict == LOST


def test_retained_object_count_counts_every_container():
    """Zero is the signature of a rejected load, so the count must be honest."""
    assert retained_object_count(MODEL) == 2  # one clock, one clock group
    assert retained_object_count(_cleared()) == 0
    assert (
        retained_object_count(
            _model(**{"case_analysis": {"a": "one"}, "derates": [{"factor": 1.0}]})
        )
        == 4
    )


def test_a_rejected_load_cannot_expect_a_preserved_constraint():
    """An oracle that expects both is contradicting the contract it asserts."""
    oracle = Oracle(
        fixture="probe",
        load_status=LOAD_REJECTED,
        expectations=(
            Expectation(
                id="clock",
                line=1,
                command="create_clock",
                verdict=PRESERVED,
                facts=(Fact(("clocks", "clk", "period"), 20.0),),
            ),
        ),
    )
    model_document = json.dumps(_model(**{"clocks": {}}))
    comparison = compare_documents(
        _trace([_record(1, "create_clock", "APPLIED")], aborted=True), model_document, oracle
    )
    # The oracle asked for PRESERVED; the contract makes it NOT_CHECKED, so the
    # two disagree and the harness is what says so.
    assert comparison.findings[0].verdict == NOT_CHECKED
    assert comparison.findings[0].differs_from(oracle.expectations[0])


def test_load_state_is_derived_from_the_aborted_flag():
    """``aborted`` is the loader's own verdict: it is what "load rejected" means."""
    assert (
        compare_documents(
            _trace([_record(1, "c", "APPLIED")]), json.dumps(MODEL), _clock_oracle(20.0)
        ).load
        == LOAD_READY
    )
    assert (
        compare_documents(
            _trace([_record(1, "c", "APPLIED")], aborted=True),
            json.dumps(MODEL),
            _clock_oracle(20.0),
        ).load
        == LOAD_REJECTED
    )
    assert load_trace(_trace([_record(1, "c", "APPLIED")])).aborted is False
    assert retained_object_count(load_model(json.dumps(MODEL))) == 2


def test_a_conflicting_retained_row_is_not_hidden_by_a_correct_one():
    """A repeatable container is one fact, not a vote (plan item 5).

    A design-wide derate expands into many retained rows. When one of them
    carries a different factor the constraint is corrupted, and the presence of
    healthy rows must not make that pass - which is what "some row matched" would
    do.
    """
    oracle = Oracle(
        fixture="probe",
        load_status=LOAD_READY,
        expectations=(
            Expectation(
                id="derate",
                line=1,
                command="set_timing_derate",
                verdict=PRESERVED,
                facts=(
                    Fact(
                        (
                            "derates",
                            matching(analysis="max", delay_kind="cell", object="design"),
                            "factor",
                        ),
                        0.95,
                    ),
                ),
            ),
        ),
    )
    document = _model(
        **{
            "derates": [
                {"analysis": "max", "delay_kind": "cell", "object": "design", "factor": 0.95},
                {"analysis": "max", "delay_kind": "cell", "object": "design", "factor": 1.05},
            ]
        }
    )
    finding = compare_documents(
        _trace([_record(1, "set_timing_derate", "APPLIED")]), json.dumps(document), oracle
    ).findings[0]

    assert finding.verdict == CHANGED, finding.detail
    assert "0.95" in finding.detail and "1.05" in finding.detail

    # The same selection with every row agreeing is the preserved case.
    document["derates"][1]["factor"] = 0.95
    assert (
        compare_documents(
            _trace([_record(1, "set_timing_derate", "APPLIED")]), json.dumps(document), oracle
        )
        .findings[0]
        .verdict
        == PRESERVED
    )
