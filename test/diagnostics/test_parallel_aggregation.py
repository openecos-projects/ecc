import pytest

from chipcompiler.diagnostics.aggregate import _persisted
from chipcompiler.diagnostics.parallel import checker_roots


@pytest.mark.parametrize(
    ("producer", "path", "consumers"),
    [
        ("rcx", "rcx_ecc/output/top_TYP_25C.spef", ["sta", "power_analysis"]),
        ("filler", "filler_ecc/output/top.def", ["drc", "lvs", "rcx"]),
    ],
)
def test_shared_input(tmp_path, producer, path, consumers):
    steps = [
        {
            "name": name,
            "failure": {
                "code": "step.input_missing",
                "facts": {"producer": producer, "path": path},
            },
        }
        for name in consumers
    ]
    roots = checker_roots(_persisted(steps, consumers, tmp_path))
    assert len(roots) == 1
    assert (
        roots[0].get("cause_step"),
        roots[0].get("recovery_start_step"),
        roots[0].get("blocked_steps"),
    ) == (
        producer,
        producer,
        consumers,
    )


def test_independent_violations_and_crash(tmp_path):
    steps = [
        {"name": name, "failure": {"code": f"{name}.{reason}"}}
        for name, reason in (
            ("drc", "violations_detected"),
            ("lvs", "violations_detected"),
            ("sta", "tool_crash"),
        )
    ]
    assert [r["code"] for r in checker_roots(_persisted(steps, [], tmp_path))] == [
        "drc.violations_detected",
        "lvs.violations_detected",
        "sta.tool_crash",
    ]


def test_missing_handshake_propagates_the_same_producer(tmp_path):
    from chipcompiler.data.handshake import StepInputs, StepRequest, UpstreamResponse
    from chipcompiler.data.step.failure import FailureKind, step_failure
    from chipcompiler.data.types import AnalysisData
    from chipcompiler.diagnostics.origin import missing_upstream

    link = UpstreamResponse("21_rcx_ecc", "rcx-attempt")
    steps = []
    for step in ("sta", "power_analysis"):
        request = StepRequest(
            tmp_path,
            step,
            "ecc",
            f"{step}_ecc",
            "attempt",
            StepInputs(),
            None,
            {AnalysisData.PARASITICS: link},
            final_step=False,
            layout_image=False,
        )
        origin = missing_upstream(request, frozenset({AnalysisData.PARASITICS})).error
        failure = step_failure(
            FailureKind.INPUT_ERROR,
            origin.message,
            log_file=None,
            workspace_dir=tmp_path,
            structured_error=origin.to_dict(),
        )
        steps.append({"name": step, "failure": failure})
    roots = checker_roots(_persisted(steps, [], tmp_path))
    assert len(roots) == 1
    assert roots[0].get("blocked_steps") == ["sta", "power_analysis"]
