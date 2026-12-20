"""Entry point for source and frozen one-shot step workers."""

from functools import partial

from chipcompiler.engine.step.input_bindings import _authoritative_request_upstream
from chipcompiler.engine.step.launch import (
    _restore_rcx_outputs,
    _worker_failure,
    execute_step_subprocess,
    execution_mode,
    is_enabled,
)
from chipcompiler.engine.step.worker.arbitration import (
    _attach_d5_arbitration,
    _diagnostic_matches_attempt,
    _sanitize_termination_record,
    _stop_event_matches_attempt,
)
from chipcompiler.engine.step.worker.runner import (
    WorkerOperations,
    _build_requested_step,
    _ResultFileObserver,
    _write_staged_text_safe,
)
from chipcompiler.engine.step.worker.runner import (
    run_step_worker as _run_step_worker,
)
from chipcompiler.params import write_step_parameter_evidence
from chipcompiler.runtime.protocol.worker import (
    _RESULT_NAME,
    PAYLOAD_SCHEMA_VERSION,
    RESULT_SCHEMA_VERSION,
    STEP_WORKER_MODULE,
    StepExecutionResult,
)
from chipcompiler.runtime.worker import process as worker
from chipcompiler.storage.artifacts.readiness import missing_design_data
from chipcompiler.storage.artifacts.response import build_step_response

__all__ = [
    "PAYLOAD_SCHEMA_VERSION",
    "RESULT_SCHEMA_VERSION",
    "STEP_WORKER_MODULE",
    "StepExecutionResult",
    "_RESULT_NAME",
    "_ResultFileObserver",
    "_restore_rcx_outputs",
    "_attach_d5_arbitration",
    "_authoritative_request_upstream",
    "_build_requested_step",
    "_diagnostic_matches_attempt",
    "_sanitize_termination_record",
    "_stop_event_matches_attempt",
    "_worker_failure",
    "_write_staged_text_safe",
    "build_step_response",
    "execute_step_subprocess",
    "execution_mode",
    "is_enabled",
    "main",
    "missing_design_data",
    "run_step_worker",
    "write_step_parameter_evidence",
]


def run_step_worker(payload: dict, result: dict, flush, *, flow_factory, tool_runner) -> bool:
    """Bind the operations when the worker receives its request."""
    return _run_step_worker(
        payload,
        result,
        flush,
        operations=WorkerOperations(
            build_step=_build_requested_step,
            missing_design_data=missing_design_data,
            write_step_parameter_evidence=write_step_parameter_evidence,
            build_step_response=build_step_response,
        ),
        flow_factory=flow_factory,
        tool_runner=tool_runner,
    )


def main() -> int:
    import chipcompiler.tools as tools_pkg
    from chipcompiler.engine.flow.runner import EngineFlow
    from chipcompiler.tools.eda import run_step as default_run_step
    from chipcompiler.tools.eda import run_step_report as default_run_step_report

    current_report_runner = getattr(tools_pkg, "run_step_report", default_run_step_report)
    if (
        tools_pkg.run_step is not default_run_step
        and current_report_runner is default_run_step_report
    ):
        runner_fn = tools_pkg.run_step
    else:
        runner_fn = current_report_runner
    handler = partial(run_step_worker, flow_factory=EngineFlow, tool_runner=runner_fn)
    return worker.worker_main(handler)


if __name__ == "__main__":
    raise SystemExit(main())
