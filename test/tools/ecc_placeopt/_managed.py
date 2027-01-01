"""Fake native writes at the managed runner boundary, using the supervisor's result validator."""

import json
from dataclasses import replace
from pathlib import Path

from chipcompiler.runtime.protocol.invocation import InvocationReport, InvocationSpec
from chipcompiler.runtime.supervisor.validation import _validate_tool_result_file
from test.tools.managed import completed


def result_report(spec: InvocationSpec, *, code=0, payload=None, raw=None) -> InvocationReport:
    path = spec.tool_result_path
    assert spec.expects_tool_result_json and path is not None and path.name == "tool-result.v1.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema_version": 1,
        "attempt_id": spec.attempt_id,
        "invocation_id": spec.invocation_id,
        "tool_id": spec.tool_id,
        "pass_id": spec.pass_id,
        "backend": spec.backend,
        "status": "ok",
        "observations": [],
        "artifacts": [],
        **(payload or {}),
    }
    path.write_text(json.dumps(document) if raw is None else raw)
    result, status = _validate_tool_result_file(
        path,
        expected_attempt_id=spec.attempt_id,
        expected_invocation_id=spec.invocation_id,
        expected_tool_id=spec.tool_id,
        expected_pass_id=spec.pass_id,
        artifact_root=spec.cwd,
    )
    return replace(completed(spec, code), tool_result=result, tool_result_status=status)


def gpu_failure(spec: InvocationSpec, **overrides) -> InvocationReport:
    return result_report(
        spec,
        code=1,
        payload={
            "status": "failed",
            "phase": "gpu_initialization",
            "solver_started": False,
            "observations": [
                {
                    "rule_id": "placeopt.gpu_init_failure",
                    "rule_version": 1,
                    "severity": "error",
                    "summary": "CUDA initialization failed",
                }
            ],
            **overrides,
        },
    )


def write_placement_outputs(spec: InvocationSpec, telemetry: dict) -> None:
    for flag, text in {
        "--output-def": "DESIGN core ;",
        "--output-verilog": "module core; endmodule",
        "--telemetry-json": json.dumps(telemetry),
        "--ppa": json.dumps({"area": 123}),
    }.items():
        path = Path(spec.argv[spec.argv.index(flag) + 1])
        assert path.parent == spec.cwd
        path.write_text(text)
