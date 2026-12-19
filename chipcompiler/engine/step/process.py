"""Run one flow step's native tool execution in a one-shot worker process."""

import json
import logging
import os
import shutil
import time
from contextlib import suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import NamedTuple

from chipcompiler.data import (
    LEC_STEP_TOOLS,
    EccOutput,
    StepEnum,
    Workspace,
    WorkspaceStep,
    is_sta_step,
)
from chipcompiler.data.flow.ledger import ledger_lock
from chipcompiler.data.handshake import (
    REQ_FILE,
    RSP_FILE,
    HandshakeError,
    ResponseStatus,
    StepRequest,
    StepResponse,
    build_step_request,
    build_step_response,
    clear_response,
    load_request,
    load_response,
    missing_design_data,
    write_request,
    write_response,
)
from chipcompiler.data.step.failure import FailureKind
from chipcompiler.data.types import AnalysisData
from chipcompiler.diagnostics.model import StepDiagnosticError
from chipcompiler.diagnostics.origin import missing_upstream
from chipcompiler.engine import worker
from chipcompiler.engine.memory import get_process_rss_mb
from chipcompiler.engine.resource_observation import new_attempt_id, start_observation
from chipcompiler.engine.step.execution import (
    STEP_WORKER_MODULE,
    StepExecutionResult,
    _prepare_log_file,
)
from chipcompiler.params import write_step_parameter_evidence

logger = logging.getLogger(__name__)

PAYLOAD_SCHEMA_VERSION = 2
RESULT_SCHEMA_VERSION = 1
_RESULT_NAME = "step-worker.v1.json"
_ENABLED_ENV = "ECC_STEP_SUBPROCESS"


def execution_mode(workspace: Workspace | None = None) -> tuple[bool, str]:
    """Resolve analysis parallelism; individual steps always run in workers."""
    from chipcompiler.data.workspace.execution import declared_step_subprocess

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
    if isinstance(result, dict) and result.get("attempt_id") == attempt_id:
        try:
            response = load_response(request.directory)
        except HandshakeError as exc:
            failure = failure or _Failure(FailureKind.ENGINE_ERROR, f"{step_tag} {exc}")
        if response is not None and response.attempt_id != attempt_id:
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
    child_terms = result.get("child_terminations") if isinstance(result, dict) else None
    step_committed = (
        failure is None
        and cancel_error is None
        and isinstance(result, dict)
        and result.get("committed") is True
    )
    resource_observation = _attach_d5_arbitration(
        resource_observation,
        attempt_id=attempt_id,
        returncode=returncode,
        step_committed=step_committed,
        cancelled=(cancel_error is not None),
        child_terminations=child_terms if isinstance(child_terms, list) else None,
    )
    return _result(
        start_time,
        peak_memory_mb - start_memory_mb,
        failure=failure,
        response=response if cancel_error is None else None,
        publication_degraded=not result or result.get("publication_degraded") is not False,
        resource_observation=resource_observation,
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
            f"{step_tag} worker did not commit authoritative generation: {result.get('error') or 'commit_uncertain'}",
        )
    if returncode != 0:
        return exited
    return None


def _attach_d5_arbitration(
    resource_observation: dict | None,
    *,
    attempt_id: str,
    returncode: int | None,
    step_committed: bool,
    cancelled: bool = False,
    child_terminations: list[dict] | None = None,
) -> dict:
    """Compute authoritative ADR-D5 arbitration outcome for a step worker execution (P0-N05, P1-12, P0-15).

    Reads the exact canonical observation keys emitted by `resource_observation.py`
    (`oom_kill_delta`, `process_tree_isolated`, `resource_domain_exclusive`,
    `victim_identity_verified`, `evidence_complete`) and incorporates any persisted
    per-invocation child wait-status when an inner tool crashed or was signalled.
    """
    from chipcompiler.engine.step.arbitration import resolve_attempt_outcome

    obs = dict(resource_observation or {})
    effective_rc = returncode
    # P0-15: Prefer an independent negative signal wait-status recorded for a child invocation
    # when the outer Python worker caught it and exited with a non-negative status.
    # Also restore confirmed stop_events (e.g. step_timeout) and domain failure codes from child invocations!
    stop_decisions: list[dict] = (
        [{"event_id": f"stop_cancel_{attempt_id}", "reason": "user_cancel", "accepted_seq": 1, "dispatch_state": "sent"}]
        if cancelled
        else []
    )
    seen_stop_ids = {s["event_id"] for s in stop_decisions}
    domain_failure_code: str | None = None
    domain_failure_confidence: str | None = None
    if child_terminations:
        for term in child_terminations:
            if not isinstance(term, dict):
                continue
            raw_stops = term.get("stop_events")
            if isinstance(raw_stops, list):
                for ev in raw_stops:
                    if isinstance(ev, dict):
                        ev_id = str(ev.get("event_id") or "")
                        if ev_id and ev_id not in seen_stop_ids:
                            stop_decisions.append(dict(ev))
                            seen_stop_ids.add(ev_id)
            if term.get("timed_out") is True and not any(
                str(s.get("reason", "")) == "step_timeout" for s in stop_decisions
            ):
                inv_id = str(term.get("invocation_id") or "inv")
                ev_id = str(term.get("effective_stop_event_id") or f"stop_timeout_{inv_id}")
                if ev_id not in seen_stop_ids:
                    stop_decisions.append(
                        {
                            "event_id": ev_id,
                            "reason": "step_timeout",
                            "accepted_seq": len(stop_decisions) + 1,
                            "dispatch_state": "sent",
                        }
                    )
                    seen_stop_ids.add(ev_id)
            if domain_failure_code is None and isinstance(term.get("domain_failure_code"), str):
                domain_failure_code = term["domain_failure_code"]
                if isinstance(term.get("domain_failure_confidence"), str):
                    domain_failure_confidence = term["domain_failure_confidence"]
        if effective_rc is None or effective_rc >= 0:
            for term in reversed(child_terminations):
                if not isinstance(term, dict):
                    continue
                child_rc = term.get("raw_returncode")
                if isinstance(child_rc, int) and not isinstance(child_rc, bool) and child_rc < 0:
                    effective_rc = child_rc
                    break

    sig_num = -effective_rc if isinstance(effective_rc, int) and effective_rc < 0 else None
    raw_delta = obs.get("oom_kill_delta")
    if raw_delta is None and "cgroup_oom_kill_delta" in obs:
        raw_delta = obs.get("cgroup_oom_kill_delta")
    oom_delta = (
        raw_delta
        if isinstance(raw_delta, int) and not isinstance(raw_delta, bool) and 0 <= raw_delta <= 9007199254740991
        else 0
    )
    exclusive = bool(
        obs.get("resource_domain_exclusive")
        if "resource_domain_exclusive" in obs
        else obs.get("cgroup_isolated", False)
    )
    tree_isolated = bool(obs.get("process_tree_isolated", False))
    victim_verified = bool(obs.get("victim_identity_verified", False))
    evidence_complete = bool(obs.get("evidence_complete", False))

    exec_facts: dict[str, object] = {
        "attempt_id": attempt_id,
        "alive": False,
        "exit_kind": "posix_child",
        "raw_returncode": effective_rc,
        "signal_number": sig_num,
        "step_bound": True,
    }
    if domain_failure_code is not None:
        exec_facts["domain_failure_code"] = domain_failure_code
    if domain_failure_confidence is not None:
        exec_facts["domain_failure_confidence"] = domain_failure_confidence
    arb = resolve_attempt_outcome(
        exec_facts,
        stop_decisions,
        {
            "all_required_committed": step_committed,
            "current_step_committed": step_committed,
        },
        {
            "oom_kill_delta": oom_delta,
            "docker_oom_killed": False,
            "process_tree_isolated": tree_isolated,
            "resource_domain_exclusive": exclusive,
            "victim_identity_verified": victim_verified,
            "evidence_complete": evidence_complete,
        },
    )
    obs["arbitration"] = arb.to_dict()
    obs["raw_returncode"] = effective_rc
    obs["signal_number"] = sig_num
    if child_terminations:
        obs["child_terminations"] = list(child_terminations)
    return obs


def _result(
    start_time: float,
    peak_memory_mb: float,
    *,
    failure: _Failure | None,
    resource_observation: dict | None = None,
    response: StepResponse | None = None,
    publication_degraded: bool = True,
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


class _ResultFileObserver:
    def __init__(self, result: dict, flush):
        self._result = result
        self._flush = flush

    def on_subflow_stage(self, _step, subflow_step) -> None:
        self._result["events"].append({"type": "subflow_stage", "subflow_step": dict(subflow_step)})
        self._flush()


def run_step_worker(
    payload: dict,
    result: dict,
    flush,
    *,
    flow_factory,
    tool_runner,
) -> bool:
    from chipcompiler.replay.capture import clear_capture_environment

    clear_capture_environment()
    result["schema_version"] = RESULT_SCHEMA_VERSION
    import chipcompiler.data as data_api

    request = load_request(Path(payload["step_directory"]))
    if request.attempt_id != payload["attempt_id"]:
        raise RuntimeError(f"{REQ_FILE} belongs to another attempt: {request.attempt_id}")
    workspace = data_api.load_workspace(directory=request.workspace_directory, read_only=True)
    if workspace is None:
        raise RuntimeError("load workspace failed")
    # The step's inputs, upstream steps and position in the flow come only from
    # req.json. The ledger stays loaded read-only for the checklist and QoR
    # evidence code, which still reads step states from it.
    workspace.flow.read_only = True
    workspace._runtime_publication_degraded = False
    step = _build_requested_step(workspace, request)
    declared_spef = getattr(getattr(workspace, "pdk", None), "spef", None)
    collected_terms: list[dict] = []
    precommitted_gen_id: str | None = None
    prev_attempt_env = os.environ.get("ECOS_ATTEMPT_ID")
    try:
        if missing := missing_design_data(request, step, declared_spef=declared_spef):
            raise missing_upstream(request, missing)
        flow = flow_factory(workspace)
        workspace._runtime_flow_observer = _ResultFileObserver(result, flush)

        flow.init_db_engine_for_step(step)
        if flow.engine_db is None:
            raise RuntimeError("ECC engine was not initialized")
        initialization_error = getattr(flow.engine_db, "initialization_error", None)
        if initialization_error is not None:
            raise initialization_error

        from chipcompiler.tools.protocol import (
            StepReport,
            active_attempt_id,
            child_termination_collector,
            deduplicate_child_terminations,
        )
        from chipcompiler.utility.log import capture_stdio_to_file

        os.environ["ECOS_ATTEMPT_ID"] = request.attempt_id
        with (
            capture_stdio_to_file(step.log.file),
            active_attempt_id(request.attempt_id),
            child_termination_collector() as collected_terms,
        ):
            engine = flow.engine_db.engine
            replay_attempt = payload.get("replay_attempt")
            if replay_attempt is not None and (
                not isinstance(replay_attempt, str)
                or len(replay_attempt) != 32
                or any(c not in "0123456789abcdef" for c in replay_attempt)
            ):
                raise ValueError("Invalid Replay attempt token")
            replay = (
                {"replay_attempt": replay_attempt, "replay_managed": True}
                if "replay_attempt" in payload
                else {}
            )

            raw_outcome = tool_runner(
                workspace=workspace,
                step=step,
                ecc_module=engine,
                **replay,
            )
            if isinstance(raw_outcome, StepReport):
                ok = raw_outcome.status == "ok"
                precommitted_gen_id = raw_outcome.committed_generation_id
                primary_diag = raw_outcome.diagnostics[0] if raw_outcome.diagnostics else None
                diag_code = primary_diag.get("code") if isinstance(primary_diag, dict) else None
                diag_conf = primary_diag.get("confidence") if isinstance(primary_diag, dict) else None
                child_terms = []
                for inv in raw_outcome.invocations:
                    trec = inv.termination_record if isinstance(inv.termination_record, dict) else {}
                    entry: dict[str, object] = {
                        "attempt_id": inv.attempt_id,
                        "invocation_id": inv.invocation_id,
                        "tool_id": inv.tool_id,
                        "raw_returncode": inv.raw_returncode,
                        "signal_number": inv.signal_number,
                        "timed_out": inv.timed_out,
                        "stop_events": list(trec.get("stop_events") or []),
                        "effective_stop_event_id": trec.get("effective_stop_event_id"),
                        "tool_result_status": inv.tool_result_status,
                    }
                    if diag_code is not None:
                        entry["domain_failure_code"] = diag_code
                    if diag_conf is not None:
                        entry["domain_failure_confidence"] = diag_conf
                    child_terms.append(entry)
                child_terms.extend(dict(t) for t in raw_outcome.child_terminations)
                deduped = deduplicate_child_terminations(child_terms)
                if deduped:
                    result["child_terminations"] = deduped
                result["step_report_status"] = raw_outcome.status
                if raw_outcome.diagnostics:
                    result["diagnostics"] = list(raw_outcome.diagnostics)
            else:
                ok = raw_outcome is True
        if collected_terms:
            result["child_terminations"] = deduplicate_child_terminations(
                [*(result.get("child_terminations") or []), *collected_terms]
            )
        result["publication_degraded"] = workspace._runtime_publication_degraded
        outputs_complete = ok and flow.check_step_result(workspace_step=step)
        if ok and not outputs_complete:
            ok = False
            if not result.get("error"):
                result["error"] = f"step {request.step} outputs incomplete"
    except (Exception, SystemExit) as exc:
        # Persist any child termination wait-status captured before raising (P0-15).
        if collected_terms:
            from chipcompiler.tools.protocol import deduplicate_child_terminations

            result["child_terminations"] = deduplicate_child_terminations(
                [*(result.get("child_terminations") or []), *collected_terms]
            )
        result["committed"] = False
        # Downstream steps must see this attempt failed, not a missing answer.
        write_step_parameter_evidence(workspace, step, request.directory)
        response = build_step_response(request, step, succeeded=False, declared_spef=declared_spef)
        if isinstance(exc, StepDiagnosticError):
            response = replace(
                response, structured_error=exc.error.to_dict(), substage=exc.error.substage or None
            )
        write_response(request.directory, response)
        raise
    finally:
        if prev_attempt_env is None:
            os.environ.pop("ECOS_ATTEMPT_ID", None)
        else:
            os.environ["ECOS_ATTEMPT_ID"] = prev_attempt_env
    # The tool has finalized its config: record the parameters that fed the step.
    write_step_parameter_evidence(workspace, step, request.directory)

    # Render optional layout thumbnail BEFORE Generation commit so it is captured atomically inside the
    # immutable Generation whenever generated (P0-N04).
    if outputs_complete and request.layout_image and not flow._is_placement_only_step(step):
        from chipcompiler.tools import save_layout_image

        try:
            rendered = save_layout_image(workspace=workspace, step=step)
        except Exception:
            result["publication_degraded"] = True
            workspace.logger.warning(
                "[STEP] %s layout image rendering failed", step.name, exc_info=True
            )
        else:
            if not rendered:
                result["publication_degraded"] = True
                workspace.logger.warning("[STEP] %s layout image was not generated", step.name)

    # P0-N04 / P1-N09: Commit authoritative immutable Generation FIRST (with independent read-only copies,
    # NEVER shared mutable hardlinks!) BEFORE publishing final successful rsp.json or ok=True!
    if outputs_complete and step.directory:
        try:
            from chipcompiler.engine.storage.generations import GenerationStore

            step_dir = Path(step.directory)
            pending_response = build_step_response(
                request, step, succeeded=True, declared_spef=declared_spef
            )
            if precommitted_gen_id == payload["attempt_id"]:
                # Generic SPI plugin path already committed this immutable Generation cleanly.
                result["active_generation_id"] = precommitted_gen_id
                result["committed"] = True
                write_response(request.directory, pending_response)
            else:
                gen_store = GenerationStore(step_dir, str(step.name or "step"))
                staging_dir = gen_store.prepare_staging(payload["attempt_id"])
                # P0-N04: Copy real step output files into independent read-only inodes inside Generation
                # (NEVER os.link mutable output/ files which would allow in-place post-commit pollution!).
                out_dir = step_dir / "output"
                if out_dir.is_dir():
                    staged_out = staging_dir / "output"
                    for src_file in out_dir.rglob("*"):
                        if not src_file.is_file() or src_file.is_symlink():
                            continue
                        rel = src_file.relative_to(out_dir)
                        dst = staged_out / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if not dst.exists():
                            shutil.copy2(src_file, dst)
                            with suppress(OSError):
                                os.chmod(dst, 0o444)
                subflow_file = step_dir / "subflow.json"
                if subflow_file.is_file():
                    shutil.copy2(subflow_file, staging_dir / "subflow.json")
                write_response(staging_dir, pending_response)
                (staging_dir / "commit-pointer.json").write_text(
                    json.dumps(
                        {
                            "attempt_id": payload["attempt_id"],
                            "step": str(step.name or "step"),
                            "tool": str(step.tool or ""),
                        },
                        sort_keys=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                commit_res = gen_store.commit_generation(payload["attempt_id"])
                result["active_generation_id"] = commit_res.generation_id
                result["committed"] = True
                write_response(request.directory, pending_response)
        except Exception as commit_exc:
            # Fail closed on generation commit error (P0-N04): NEVER return ok=True or publish succeeded rsp.json!
            ok = False
            outputs_complete = False
            result["committed"] = False
            result["error"] = f"generation commit failed for step {request.step}: {commit_exc}"
            write_response(
                request.directory,
                build_step_response(request, step, succeeded=False, declared_spef=declared_spef),
            )
    else:
        result["committed"] = bool(outputs_complete)
        write_response(
            request.directory,
            build_step_response(request, step, succeeded=outputs_complete, declared_spef=declared_spef),
        )
    if not ok and not result.get("error"):
        result["error"] = f"step {request.step} reported failure"
    return ok


def _build_requested_step(workspace: Workspace, request: StepRequest) -> WorkspaceStep:
    from chipcompiler.tools import create_step

    inputs = request.inputs
    step = create_step(
        workspace=workspace,
        step=request.step,
        eda=request.tool,
        input_def=inputs.design.def_,
        input_verilog=inputs.design.verilog,
        input_db=inputs.golden_verilog if request.tool in LEC_STEP_TOOLS else inputs.design.db,
        input_gds=inputs.design.gds,
        step_directory=request.directory,
        initialize_config=False,
    )
    if step is None:
        raise RuntimeError(f"step {request.step}({request.tool}) could not be built in the worker")
    if step.directory is None or Path(step.directory) != request.directory:
        raise RuntimeError(
            f"step {request.step} builds into {step.directory}, not {request.directory}"
        )
    if inputs.spef and isinstance(step.output, EccOutput):
        step.output.spef = list(inputs.spef)
    return step


def main() -> int:
    import chipcompiler.tools as tools_pkg
    from chipcompiler.engine.flow.runner import EngineFlow
    from chipcompiler.tools.eda import run_step as default_run_step
    from chipcompiler.tools.eda import run_step_report as default_run_step_report

    # Production always invokes typed `run_step_report` so StepReport invocations and child
    # wait-status facts reach the worker result and D5 arbitration directly (P0-15 / P0-N05).
    # If a unit test explicitly monkeypatches `chipcompiler.tools.run_step` without patching
    # `run_step_report`, honor the test double cleanly.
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
