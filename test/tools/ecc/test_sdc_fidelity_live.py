"""Job A: regenerate the fidelity evidence live and compare it to the hand oracles.

Nothing here is read from a checked-in capture. Each case is evaluated by iSTA
itself and the two evidence documents are compared to the hand-written oracle in
:mod:`test.tools.ecc.sdc_fidelity_matrix` before the fixture ends.

The design is the bundled micro-design in ``fixtures/sdc_micro`` - Liberty, LEF
and netlist all ship with the tests - so **no external PDK is involved** and the
test can never be skipped for a missing one. A missing or under-powered iSTA is a
failure, not a skip: the harness that certifies constraint fidelity must not be
the thing that quietly stops running.

"iSTA" here means the **source build** (plan §8, Job A). The evidence documents
come from ``ecc_py.sdc_trace_json`` / ``ecc_py.sdc_model_json``, which only exist
in an ecc-tools build that carries the fidelity exports; a stale or wheel-only
build fails this test rather than passing on old behaviour.
"""

import importlib
import json
from pathlib import Path

import pytest

from chipcompiler.data.timing.compare import compare_documents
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
        for name in ("sdc_trace_json", "sdc_model_json", "db_init", "verilog_init", "init_sta")
        if not hasattr(ecc_py, name)
    ]
    assert not missing, (
        f"ecc_py is missing {missing}; Job A needs an ecc-tools source build carrying the "
        f"SDC fidelity exports (see ecc-tools PR 'SDC fidelity trace, model dump and evidence "
        f"exports')"
    )
    return ecc_py


def _write_db_config(work: Path) -> Path:
    config = {
        "INPUT": {
            "tech_lef_path": str(MICRO / "micro.tech.lef"),
            "lef_paths": [str(MICRO / "micro.cells.lef")],
            "def_path": "",
            "verilog_path": str(MICRO / "micro.v"),
            "lib_path": [str(MICRO / "micro_max.lib")],
            "sdc_path": "",
            "spef": "",
        },
        "OUTPUT": {"output_dir_path": str(work / "output")},
        "LayerSettings": {"routing_layer_1st": "M1"},
    }
    path = work / "db.json"
    path.write_text(json.dumps(config, indent=2))
    return path


@pytest.fixture(scope="module")
def micro_design(tmp_path_factory):
    """Load the bundled micro-design once; every case then just swaps the SDC."""
    ecc_py = _ecc_py()
    work = tmp_path_factory.mktemp("sdc_micro")
    (work / "output").mkdir()
    db_config = _write_db_config(work)

    assert ecc_py.db_init(config_path=str(db_config), output_path=str(work / "output")) is True
    assert ecc_py.tech_lef_init(str(MICRO / "micro.tech.lef")) is True
    assert ecc_py.lef_init([str(MICRO / "micro.cells.lef")]) is True
    assert ecc_py.verilog_init(str(MICRO / "micro.v"), TOP) is True
    assert ecc_py.lib_init([str(MICRO / "micro_max.lib")]) is True

    def evaluate(sdc_text: str) -> tuple[str, str]:
        sdc = work / "case.sdc"
        sdc.write_text(sdc_text)
        assert ecc_py.sdc_init(str(sdc)) is True
        # A rejected load is an expected outcome for some fixtures, so the return
        # value is not asserted here - the oracle says what must happen.
        ecc_py.init_sta(
            "", {"-temp_directory_path": str(work / "output" / "sta"), "-thread_number": "2"}
        )
        try:
            return str(ecc_py.sdc_trace_json()), str(ecc_py.sdc_model_json())
        finally:
            ecc_py.destroy_sta()

    return evaluate


@pytest.mark.parametrize("case", MATRIX, ids=lambda case: case.name)
def test_live_evidence_meets_the_hand_oracle(micro_design, case: Case):
    """iSTA must reach what a human wrote down, on evidence produced just now."""
    trace_document, model_document = micro_design(case.sdc)
    comparison = compare_documents(trace_document, model_document, case.oracle)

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
