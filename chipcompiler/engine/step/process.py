"""Run one flow step's native tool execution in a one-shot worker process."""

import json
import logging
import os
import time
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from chipcompiler.data import (
    EccOutput,
    StepEnum,
    Workspace,
    WorkspaceStep,
    is_sta_step,
)
from chipcompiler.data.handshake.codec import REQ_FILE, RSP_FILE, HandshakeError, load_response
from chipcompiler.data.handshake.messages import ResponseStatus, StepResponse
from chipcompiler.data.step.failure_types import FailureKind
from chipcompiler.data.types import AnalysisData
from chipcompiler.engine import worker
from chipcompiler.engine.memory import get_process_rss_mb
from chipcompiler.engine.resource_observation import new_attempt_id, start_observation
from chipcompiler.engine.step.execution import (
    STEP_WORKER_MODULE,
    StepExecutionResult,
    _prepare_log_file,
)
from chipcompiler.engine.step.worker.arbitration import (
    _attach_d5_arbitration,
    _diagnostic_matches_attempt,
    _sanitize_termination_record,
    _stop_event_matches_attempt,
)
from chipcompiler.engine.step.worker.runner import (
    RESULT_SCHEMA_VERSION,
    _authoritative_request_upstream,
    _build_requested_step,
    _ResultFileObserver,
    _write_staged_text_safe,
    main,
    run_step_worker,
)
from chipcompiler.params import write_step_parameter_evidence
from chipcompiler.storage.artifacts.handshake import (
    clear_response,
    load_verified_response,
    write_request,
    write_response,
)
from chipcompiler.storage.artifacts.readiness import missing_design_data
from chipcompiler.storage.artifacts.request import build_step_request
from chipcompiler.storage.artifacts.response import build_step_response
from chipcompiler.storage.ledger.writer import ledger_lock

logger = logging.getLogger(__name__)

PAYLOAD_SCHEMA_VERSION = 2
_RESULT_NAME = "step-worker.v1.json"
_ENABLED_ENV = "ECC_STEP_SUBPROCESS"

__all__ = [
    "PAYLOAD_SCHEMA_VERSION",
    "RESULT_SCHEMA_VERSION",
    "_ResultFileObserver",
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


def execution_mode(workspace: Workspace | None = None) -> tuple[bool, str]:
    """Resolve analysis parallelism; individual steps always run in workers."""
    from chipcompiler.data.flow.controls import declared_step_subprocess

    if _ENABLED_ENV in os.environ:
        return os.environ[_ENABLED_ENV] != "0", _ENABLED_ENV
    declared = declared_step_subprocess(workspace.flow.data) if workspace is not None else None
    if declared is not None:
        return declared, "home/flow.json"
    return True, "default"


def is_enabled(workspace: Workspace | None = None) -> bool:
    """Return whether independent analysis steps may run concurrently."""
    return execution_mode(workspace)[0]


def execute_step_subprocess(
    workspace: Workspace,
    workspace_step: WorkspaceStep,
    *,
    observer=None,
    started_at: float | None = None,
    worker_module: str = STEP_WORKER_MODULE,
    layout_image: bool = True,
    replay_attempt: str | None = None,
) -> StepExecutionResult:
    start_time = time.time() if started_at is None else started_at
    step_tag = f"{workspace_step.name}({workspace_step.tool})"
    log_file = _prepare_log_file(workspace_step)
    result_path = Path(os.path.dirname(log_file) or ".") / _RESULT_NAME
    attempt_id = new_attempt_id()

    try:
        # Sibling steps of a parallel wave commit to the same ledger records.
        with ledger_lock(workspace.flow):
            request = build_step_request(
                Path(workspace.directory),
                workspace.flow.steps(),
                workspace_step,
                attempt_id=attempt_id,
                layout_image=layout_image,
            )
        write_request(request)
        clear_response(request.directory)
    except (OSError, ValueError) as exc:
        return _result(
            start_time,
            0.0,
            failure=_Failure(
                FailureKind.ENGINE_ERROR, f"{step_tag} {REQ_FILE} was not written: {exc}"
            ),
        )
    payload = {
        "schema_version": PAYLOAD_SCHEMA_VERSION,
        "step_directory": str(request.directory),
        "attempt_id": attempt_id,
        # Presence reserves Replay lifecycle ownership for the flow, even
        # when Replay was disabled or parent preparation failed.
        "replay_attempt": replay_attempt,
    }

    try:
        if log_file:
            with open(log_file, "ab") as log_handle:
                process = worker.spawn(
                    worker_module,
                    payload,
                    result_path=result_path,
                    stdout=log_handle,
                    cwd=str(workspace.directory),
                )
        else:
            process = worker.spawn(
                worker_module,
                payload,
                result_path=result_path,
                stdout=None,
                cwd=str(workspace.directory),
            )
    except (OSError, RuntimeError) as exc:
        return _result(
            start_time,
            0.0,
            failure=_Failure(FailureKind.ENGINE_ERROR, f"{step_tag} worker failed to start: {exc}"),
        )

    resource_observation = None
    resources = None
    start_memory_mb = 0.0
    peak_memory_mb = 0.0
    failure: _Failure | None = None
    cancel_error = None
    emitted = 0
    returncode = None
    try:
        workspace.logger.info("[STEP] %s pid=%s worker started", step_tag, process.pid)
        memory_reader = get_process_rss_mb
        if is_sta_step(workspace_step):
            from chipcompiler.tools.ecc.sta_parallel import get_sta_process_rss_mb

            memory_reader = get_sta_process_rss_mb
        start_memory_mb = memory_reader(process.pid)
        peak_memory_mb = start_memory_mb
        resources = start_observation(
            process.pid,
            attempt_id=attempt_id,
            isolated=True,
            step=workspace_step.name,
            tool=workspace_step.tool,
        )

        def on_poll(result: dict | None) -> None:
            nonlocal emitted, peak_memory_mb
            peak_memory_mb = max(peak_memory_mb, memory_reader(process.pid))
            emitted = _replay_events(result, workspace_step, observer, emitted, attempt_id)

        def cancel() -> None:
            nonlocal cancel_error
            callback = getattr(observer, "raise_if_cancelled", None)
            if not callable(callback):
                return
            try:
                callback()
            except (Exception, SystemExit) as exc:
                cancel_error = exc
                raise

        try:
            returncode = worker.poll_until_exit(
                process, result_path=result_path, on_poll=on_poll, cancel=cancel
            )
        except (Exception, SystemExit) as exc:
            if cancel_error is not exc:
                raise
            on_poll(worker.read_result(result_path))
            failure = _Failure(
                FailureKind.CANCELLED, f"{step_tag} cancelled: {str(exc) or type(exc).__name__}"
            )
    finally:
        try:
            if resources is not None:
                resource_observation = resources.finish()
        finally:
            worker.terminate_process_group(process)

    result = worker.read_result(result_path)
    _reload_subflow_state(workspace_step, result, attempt_id)
    if failure is None:
        failure = _worker_failure(step_tag, result, returncode, attempt_id)
    response = None
    result_dict = result if isinstance(result, dict) else None
    result_matches_attempt = result_dict is not None and result_dict.get("attempt_id") == attempt_id
    if result_matches_attempt and result_dict is not None:
        if result_dict.get("committed") is True:
            raw_sha = result_dict.get("manifest_sha256")
            raw_gen = result_dict.get("active_generation_id")
            expected_sha = raw_sha if isinstance(raw_sha, str) and raw_sha else None
            expected_gen = raw_gen if isinstance(raw_gen, str) and raw_gen else None
            if expected_sha is not None and expected_gen == attempt_id:
                response = load_verified_response(
                    request.directory,
                    expected_attempt_id=attempt_id,
                    expected_manifest_sha256=expected_sha,
                    expected_step=request.step,
                    require_committed=True,
                )
            if response is not None:
                mirror_ok = False
                with suppress(HandshakeError, OSError, UnicodeDecodeError):
                    mirror_rsp = load_response(request.directory)
                    mirror_ok = (
                        mirror_rsp is not None
                        and mirror_rsp.attempt_id == attempt_id
                        and mirror_rsp.step == request.step
                    )
                if not mirror_ok:
                    with suppress(OSError):
                        write_response(request.directory, response)
        else:
            try:
                response = load_response(request.directory)
            except (HandshakeError, OSError, UnicodeDecodeError) as exc:
                failure = failure or _Failure(FailureKind.ENGINE_ERROR, f"{step_tag} {exc}")
            if response is not None and (
                response.attempt_id != attempt_id or response.step != request.step
            ):
                response = None
    if failure is None and response is None:
        failure = _Failure(
            FailureKind.ENGINE_ERROR,
            f"{step_tag} worker did not publish {RSP_FILE} for this attempt.",
        )
    if failure is None and response is not None and response.status is not ResponseStatus.SUCCESS:
        # The worker found the step's outputs incomplete; files left by an
        # earlier run must not pass the parent's own output check.
        failure = _Failure(
            FailureKind.OUTPUTS_MISSING, f"{step_tag} did not produce the required outputs."
        )
    if (
        response is not None
        and response.status is ResponseStatus.SUCCESS
        and result is not None
        and result.get("done") is True
        and workspace_step.name == StepEnum.RCX.value
        and cancel_error is None
        and (failure is None or result.get("ok") is False)
    ):
        rcx_error = _restore_rcx_outputs(
            workspace_step, response.outputs.get(AnalysisData.PARASITICS, ())
        )
        if rcx_error is not None:
            failure = _Failure(FailureKind.OUTPUTS_MISSING, rcx_error)
    if (
        isinstance(result, dict)
        and result.get("attempt_id") == attempt_id
        and result.get("done") is True
    ):
        try:
            from chipcompiler.data.parameter import load_parameter, parameters_have_chip_identity

            parameter_path = workspace.parameters.path
            if parameter_path is None:
                raise ValueError("worker parameter path is missing")
            parameters = load_parameter(parameter_path)
            if not parameters_have_chip_identity(parameters.data):
                raise ValueError("worker parameters are missing the chip identity")
            workspace.parameters = parameters
        except (OSError, ValueError) as exc:
            failure = failure or _Failure(
                FailureKind.ENGINE_ERROR,
                f"{step_tag} worker parameters could not be reloaded: {exc}",
            )
    raw_child_terms = (
        result_dict.get("child_terminations")
        if result_matches_attempt and result_dict is not None
        else None
    )
    child_terms = raw_child_terms if isinstance(raw_child_terms, list) else None
    raw_diags = (
        result_dict.get("diagnostics")
        if result_matches_attempt and result_dict is not None
        else None
    )
    result_diags = (
        tuple(
            d
            for d in raw_diags
            if isinstance(d, dict) and _diagnostic_matches_attempt(d, attempt_id)
        )
        if isinstance(raw_diags, list)
        else ()
    )
    step_committed = (
        failure is None
        and cancel_error is None
        and result_matches_attempt
        and result_dict is not None
        and result_dict.get("committed") is True
    )
    pointer_degraded = False
    if (
        step_committed
        and result_dict is not None
        and not getattr(workspace.flow, "read_only", False)
    ):
        flow_steps = (
            workspace.flow.data.get("steps", [])
            if isinstance(getattr(workspace.flow, "data", None), dict)
            else []
        )
        has_ledger_step = any(
            isinstance(s, dict) and s.get("name") == workspace_step.name for s in flow_steps
        )
        if has_ledger_step:
            active_gen = result_dict.get("active_generation_id")
            manifest_sha = result_dict.get("manifest_sha256")
            if (
                not isinstance(active_gen, str)
                or not active_gen
                or active_gen != attempt_id
                or not isinstance(manifest_sha, str)
                or not manifest_sha
            ):
                pointer_degraded = True
                failure = failure or _Failure(
                    FailureKind.ENGINE_ERROR,
                    f"{step_tag} missing complete generation metadata for ledger pointer.",
                )
                step_committed = False
            else:
                from chipcompiler.storage.ledger.writer import commit_step_generation_pointer

                pointer_ok = commit_step_generation_pointer(
                    workspace.flow,
                    workspace_step.name,
                    active_gen,
                    manifest_sha,
                )
                if not pointer_ok:
                    pointer_degraded = True
                    failure = failure or _Failure(
                        FailureKind.ENGINE_ERROR,
                        f"{step_tag} failed to persist authoritative ledger generation pointer.",
                    )
                    step_committed = False
    resource_observation = _attach_d5_arbitration(
        resource_observation,
        attempt_id=attempt_id,
        returncode=returncode,
        step_committed=step_committed,
        cancelled=(cancel_error is not None),
        child_terminations=child_terms,
        diagnostics=result_diags,
    )
    return _result(
        start_time,
        peak_memory_mb - start_memory_mb,
        failure=failure,
        response=response if cancel_error is None else None,
        publication_degraded=pointer_degraded
        or not result_matches_attempt
        or result_dict is None
        or result_dict.get("publication_degraded") is not False,
        resource_observation=resource_observation,
        diagnostics=result_diags,
        arbitration=resource_observation.get("arbitration")
        if isinstance(resource_observation, dict)
        else None,
    )


def _reload_subflow_state(step: WorkspaceStep, result: dict | None, attempt_id: str) -> None:
    if isinstance(result, dict) and result.get("attempt_id") != attempt_id:
        return
    subflow = getattr(step, "subflow", None)
    path = getattr(subflow, "path", None)
    if not path:
        return
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    steps = data.get("steps")
    if isinstance(steps, list) and all(isinstance(item, dict) for item in steps):
        step.subflow.steps = steps


def _restore_rcx_outputs(step: WorkspaceStep, spef: tuple[Path, ...]) -> str | None:
    from chipcompiler.tools.ecc.spef_io import is_spef_path, spef_logical_stem

    output = step.output
    if (
        not isinstance(output, EccOutput)
        or output.dir is None
        or not spef
        or any(
            path.parent != Path(output.dir) or not is_spef_path(path) or not spef_logical_stem(path)
            for path in spef
        )
        or len({spef_logical_stem(p) for p in spef}) != len(spef)
    ):
        return "RCX worker did not return a valid published SPEF set"
    output.spef[:] = list(spef)
    return None


class _Failure(NamedTuple):
    kind: FailureKind
    message: str


def _worker_failure(
    step_tag: str, result: dict | None, returncode: int | None, attempt_id: str
) -> _Failure | None:
    """How the worker's own wait-status and result say the step failed (P0-14, P0-15, P0-N05).

    Independent POSIX negative wait-status (signal termination) ALWAYS takes precedence over
    an in-process JSON error message so a fatal native crash or SIGKILL can never be masked
    as a generic tool error.
    """
    exit_kind = (
        FailureKind.TOOL_CRASH
        if returncode is not None and returncode < 0
        else FailureKind.TOOL_ERROR
    )
    exited = _Failure(exit_kind, f"{step_tag} worker exited with code {returncode}.")
    # P0-14 / P0-15: Authoritative kernel signal termination outranks any child-written JSON result.
    if returncode is not None and returncode < 0:
        return exited
    if not isinstance(result, dict):
        return exited
    if result.get("attempt_id") != attempt_id:
        if returncode != 0:
            return exited
        return _Failure(
            FailureKind.ENGINE_ERROR, f"{step_tag} worker result has a mismatched attempt id."
        )
    if result.get("done") is not True:
        return exited
    if result.get("ok") is not True:
        return _Failure(
            FailureKind.TOOL_ERROR, f"{step_tag} worker reported failure: {result.get('error')}"
        )
    if result.get("committed") is not True:
        return _Failure(
            FailureKind.ENGINE_ERROR,
            f"{step_tag} worker did not commit authoritative generation: "
            f"{result.get('error') or 'commit_uncertain'}",
        )
    if returncode != 0:
        return exited
    return None


def _result(
    start_time: float,
    peak_memory_mb: float,
    *,
    failure: _Failure | None,
    resource_observation: dict | None = None,
    response: StepResponse | None = None,
    publication_degraded: bool = True,
    diagnostics: tuple[dict[str, object], ...] = (),
    arbitration: dict[str, object] | None = None,
) -> StepExecutionResult:
    peak_memory_mb = 0 if peak_memory_mb < 0 else round(peak_memory_mb, 3)
    elapsed = time.time() - start_time
    return StepExecutionResult(
        publication_degraded=publication_degraded,
        error=failure.message if failure is not None else None,
        substage=response.substage if response else None,
        structured_error=response.structured_error if response else None,
        error_kind=failure.kind if failure is not None else None,
        elapsed_seconds=elapsed,
        peak_memory_mb=peak_memory_mb,
        runtime=f"{int(elapsed // 3600)}:{int((elapsed % 3600) // 60)}:{int(elapsed % 60)}",
        resource_observation=resource_observation,
        diagnostics=diagnostics,
        arbitration=arbitration,
    )


def _replay_events(
    result: dict | None,
    workspace_step: WorkspaceStep,
    observer,
    emitted: int,
    attempt_id: str,
) -> int:
    callback = getattr(observer, "on_subflow_stage", None)
    if (
        not callable(callback)
        or not isinstance(result, dict)
        or result.get("attempt_id") != attempt_id
    ):
        return emitted
    events = result.get("events")
    if not isinstance(events, list):
        return emitted
    for event in events[emitted:]:
        if isinstance(event, dict) and event.get("type") == "subflow_stage":
            callback(workspace_step, dict(event.get("subflow_step") or {}))
    return len(events)


if __name__ == "__main__":
    raise SystemExit(main())
