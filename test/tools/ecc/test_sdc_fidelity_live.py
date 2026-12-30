"""Job A: regenerate the fidelity evidence live and compare it to the hand oracles.

Nothing here is read from a checked-in capture. Each case is evaluated by iSTA
itself and the two evidence documents are compared to the hand-written oracle in
:mod:`test.tools.ecc.sdc_fidelity_matrix` before the fixture ends. TA-1 goes one
step further and runs analysis, so the hand-computed slack is checked against what
the engine actually reaches - and so is the decomposition each path breaks into.

The design is the bundled micro-design in ``fixtures/sdc_micro`` - Liberty, LEF
and netlist all ship with the tests - so **no external PDK is involved** and the
test can never be skipped for a missing one. A missing or under-powered iSTA is a
failure, not a skip: the harness that certifies constraint fidelity must not be
the thing that quietly stops running.

"iSTA" here means the **source build** (plan §8, Job A). The evidence documents
come from ``ecc_py.sdc_trace_json`` / ``ecc_py.sdc_model_json`` / ``ecc_py.sta_slack``,
which only exist in an ecc-tools build that carries the fidelity exports; a stale
or wheel-only build fails this test rather than passing on old behaviour.
"""

import importlib
import json
from pathlib import Path

import pytest

from chipcompiler.data.timing.compare import compare_documents
from chipcompiler.data.timing.oracle import LOAD_READY
from chipcompiler.data.timing.timing_assert import (
    CASE_CLOCK,
    CASE_CONSTRAINTS,
    TIMING_CASES,
    check_timing,
)
from chipcompiler.data.timing.trace import (
    ATTRIBUTION_PROVEN,
    AppliedObject,
    ParsedOption,
    SelectorResolution,
    load_trace,
)
from test.tools.ecc.sdc_fidelity_matrix import MATRIX, Case

MICRO = Path(__file__).parent / "fixtures" / "sdc_micro"
TOP = "micro"


def _ecc_py():
    """The iSTA bindings, or a loud failure - never a skip.

    Imported through ``importlib`` like the rest of ECC's bridge
    (``chipcompiler/tools/ecc/module.py``): ``ecc_tools_bin`` is an installed
    native package, not a typed dependency.
    """
    ecc_py = importlib.import_module("ecc_tools_bin.ecc_py")

    missing = [
        name
        for name in (
            "set_sdc_trace_enabled",
            "sdc_trace_json",
            "sdc_model_json",
            "sta_slack",
            "db_init",
            "verilog_init",
            "init_sta",
            "run_sta",
        )
        if not hasattr(ecc_py, name)
    ]
    assert not missing, (
        f"ecc_py is missing {missing}; Job A needs an ecc-tools source build carrying the "
        f"SDC fidelity exports (openecos-projects/ecc-tools#484)"
    )
    return ecc_py


@pytest.fixture(scope="module")
def micro_design(tmp_path_factory):
    """Load the bundled micro-design once; each case then swaps the SDC.

    Yields two callables. ``evaluate`` returns the two fidelity documents;
    ``measure`` runs analysis and returns the slack rows. A rejected load is an
    expected outcome for some fixtures, so neither asserts the init result - the
    oracle says what must happen.
    """
    ecc_py = _ecc_py()
    work = tmp_path_factory.mktemp("sdc_micro")
    (work / "output").mkdir()
    max_lib, min_lib = str(MICRO / "micro_max.lib"), str(MICRO / "micro_min.lib")

    config = {
        "INPUT": {
            "tech_lef_path": str(MICRO / "micro.tech.lef"),
            "lef_paths": [str(MICRO / "micro.cells.lef")],
            "def_path": "",
            "verilog_path": str(MICRO / "micro.v"),
            "lib_path": [max_lib, min_lib],
            "sdc_path": "",
            "spef": "",
        },
        "OUTPUT": {"output_dir_path": str(work / "output")},
        "LayerSettings": {"routing_layer_1st": "M1"},
    }
    db_config = work / "db.json"
    db_config.write_text(json.dumps(config, indent=2))

    assert ecc_py.db_init(config_path=str(db_config), output_path=str(work / "output")) is True
    assert ecc_py.tech_lef_init(str(MICRO / "micro.tech.lef")) is True
    assert ecc_py.lef_init([str(MICRO / "micro.cells.lef")]) is True
    assert ecc_py.verilog_init(str(MICRO / "micro.v"), TOP) is True
    assert ecc_py.lib_init([max_lib, min_lib]) is True

    def _start(sdc_text: str) -> bool:
        """Evaluate one SDC; returns whether iSTA accepted the load."""
        ecc_py.set_sdc_trace_enabled(True)
        sdc = work / "case.sdc"
        sdc.write_text(sdc_text)
        assert ecc_py.sdc_init(str(sdc)) is True
        loaded = ecc_py.init_sta(
            "",
            {"-temp_directory_path": str(work / "output" / "sta"), "-thread_number": "2"},
            [min_lib],
        )
        return loaded is True

    def evaluate(sdc_text: str) -> tuple[str, str, bool]:
        loaded = _start(sdc_text)
        try:
            return str(ecc_py.sdc_trace_json()), str(ecc_py.sdc_model_json()), loaded
        finally:
            ecc_py.destroy_sta()

    def measure(sdc_text: str) -> list[dict]:
        loaded = _start(sdc_text)
        try:
            # A timing run needs a session that actually became ready. A load the
            # engine refused is a real failure here, not something to read slack
            # out of.
            assert loaded, "init_sta must accept a fixture before its slack can be checked"
            assert ecc_py.run_sta() is True
            assert ecc_py.is_timing_ready() is True, "run_sta must leave the session ready"
            return [dict(row) for row in ecc_py.sta_slack()]
        finally:
            ecc_py.destroy_sta()

    return evaluate, measure


def test_live_trace_carries_gap1_evidence(micro_design):
    """The live native producer must expose the Gap 1 contract, not just parse it.

    This test is deliberately separate from the golden oracle: it checks channel
    [B]'s shape and attribution directly. It uses only the bundled micro-design,
    and a wheel without the fields fails here instead of passing silently.
    """
    evaluate, _ = micro_design
    trace_document, _, _ = evaluate(
        "create_clock -name clk -period 10 [get_ports clk]\nset_load 0.4 [get_ports out]\n"
    )
    trace = load_trace(trace_document)

    assert trace.enabled is True
    clock = trace.record_at(1)
    assert clock.options_parsed == (
        ParsedOption("-name", "clk", is_switch=False),
        ParsedOption("-period", "10", is_switch=False),
        ParsedOption("objects", "clk", is_switch=False),
    )
    assert clock.selector_exprs == ("[get_ports clk]",)
    assert clock.resolved_objects == ("clk",)
    assert clock.resolution_attribution == ATTRIBUTION_PROVEN
    assert clock.selector_resolutions == (
        SelectorResolution("[get_ports clk]", ("clk",), 1, ATTRIBUTION_PROVEN),
    )
    assert (clock.applied_to_attribution, clock.applied_to_scope) == (
        ATTRIBUTION_PROVEN,
        "CLOCK_DEFINITION",
    )
    assert AppliedObject("port", "clk", "clock_source") in clock.applied_to

    load = trace.record_at(2)
    assert load.selector_exprs == ("[get_ports out]",)
    assert load.resolved_objects == ("out",)
    assert load.resolution_attribution == ATTRIBUTION_PROVEN
    assert (load.applied_to_attribution, load.applied_to_scope) == (
        ATTRIBUTION_PROVEN,
        "OBJECTS",
    )
    assert AppliedObject("port", "out", "target") in load.applied_to


@pytest.mark.parametrize("case", MATRIX, ids=lambda case: case.name)
def test_live_evidence_meets_the_hand_oracle(micro_design, case: Case):
    """iSTA must reach what a human wrote down, on evidence produced just now."""
    evaluate, _ = micro_design
    trace_document, model_document, loaded = evaluate(case.sdc)
    comparison = compare_documents(trace_document, model_document, case.oracle)

    # The engine's own answer must agree with what the evidence shows: a ready
    # load and an accepted init go together, and so do their opposites.
    expected_loaded = case.oracle.load_status == LOAD_READY
    assert loaded == expected_loaded, (
        f"{case.name}: init_sta returned {loaded}, expected {expected_loaded}"
    )
    assert comparison.load == case.oracle.load_status, (
        f"{case.name}: load outcome {comparison.load}, expected {case.oracle.load_status}"
    )
    if case.oracle.load_status == "LOAD_REJECTED":
        assert comparison.retained == 0, (
            f"{case.name}: a rejected load must retain nothing, got {comparison.retained}"
        )
    else:
        assert comparison.retained > 0, f"{case.name}: a ready load must retain its constraints"

    for expectation, finding in zip(case.oracle.expectations, comparison.findings, strict=True):
        problem = finding.differs_from(expectation)
        assert not problem, (
            f"{case.name}/{expectation.id}: {problem}\n  detail: {finding.detail}\n"
            f"  trace: {trace_document}\n  model: {model_document}"
        )


@pytest.mark.parametrize("expectation", TIMING_CASES, ids=lambda case: case.name)
def test_ta1_slack_matches_the_hand_computation(micro_design, expectation):
    """TA-1 (plan §4.3): the slack a human computed, and the arcs it came from.

    Checking only the sum would let a wrong decomposition pass - 1.0 + 3.0 and
    0.8 + 3.2 are both 4.0. Both are asserted.
    """
    _, measure = micro_design
    rows = measure(CASE_CLOCK + CASE_CONSTRAINTS[expectation.name])
    problems = check_timing(rows, expectation)
    assert not problems, "\n".join(problems) + f"\n  rows: {rows}"
