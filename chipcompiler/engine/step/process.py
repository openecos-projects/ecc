"""Run one flow step's native tool execution in a one-shot worker process."""

import json
import logging
import os
import time
from collections.abc import Mapping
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
    load_verified_response,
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
                from chipcompiler.data.flow.ledger import commit_step_generation_pointer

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


def _diagnostic_matches_attempt(diag: Mapping[str, object], attempt_id: str) -> bool:
    """Reject any nested diagnostic bound to a foreign attempt_id (F05 / R6-01)."""
    top_att = diag.get("attempt_id")
    if isinstance(top_att, str) and top_att and top_att != attempt_id:
        return False
    corr = diag.get("correlation")
    if isinstance(corr, Mapping):
        corr_att = corr.get("attempt_id")
        if isinstance(corr_att, str) and corr_att and corr_att != attempt_id:
            return False
    return True


def _stop_event_matches_attempt(
    ev: object,
    attempt_id: str,
    *,
    invocation_id: str | None = None,
) -> bool:
    """Reject any stop event explicitly bound to a foreign attempt_id or invocation_id (R10-09)."""
    from chipcompiler.tools.protocol import stop_event_matches_scope

    return stop_event_matches_scope(ev, attempt_id=attempt_id, invocation_id=invocation_id)


def _sanitize_termination_record(
    raw_term: object,
    *,
    attempt_id: str,
    expected_invocation_id: str | None = None,
    allow_untagged_attempt: bool = False,
) -> dict[str, object] | None:
    """Delegate to the single canonical termination sanitizer in ``tools.protocol`` (R10-09)."""
    from chipcompiler.tools.protocol import sanitize_termination_record

    return sanitize_termination_record(
        raw_term,
        attempt_id=attempt_id,
        expected_invocation_id=expected_invocation_id,
        allow_untagged_attempt=allow_untagged_attempt,
    )


def _authoritative_request_upstream(
    workspace: Workspace,
    request: StepRequest,
) -> dict[str, str]:
    """Derive immutable expected upstream provenance from accepted ``req.json`` links (R10-08)."""
    from chipcompiler.data.step import (
        STEP_DIRECTORIES,
        recorded_step_directory,
        unindexed_step_directory,
    )
    from chipcompiler.tools.protocol import merge_upstream_generations

    dir_to_step: dict[str, str] = {
        directory: step_name for step_name, directory in STEP_DIRECTORIES.items()
    }
    flow_obj = getattr(workspace, "flow", None)
    steps_attr = getattr(flow_obj, "steps", None)
    raw_steps = steps_attr() if callable(steps_attr) else steps_attr
    flow_data = getattr(flow_obj, "data", None)
    if not raw_steps and isinstance(flow_data, Mapping):
        raw_steps = flow_data.get("steps", ())
    flow_steps = raw_steps if isinstance(raw_steps, (list, tuple)) else ()
    for record in flow_steps:
        if not isinstance(record, Mapping):
            continue
        rec_name = record.get("name")
        if not isinstance(rec_name, str) or not rec_name:
            continue
        try:
            rec_dir = recorded_step_directory(record)
        except ValueError:
            continue
        dir_to_step[rec_dir] = rec_name
        dir_to_step[unindexed_step_directory(rec_dir)] = rec_name

    links = []
    if request.design_source is not None:
        links.append(request.design_source)
    links.extend(request.upstream.values())

    from chipcompiler.data.handshake.files import link_requires_committed_verification
    from chipcompiler.diagnostics.model import WorkspaceError

    authoritative: dict[str, str] = {}
    for link in links:
        if link is None or not link.attempt_id:
            continue
        step_dir_name = link.step_directory
        step_name = dir_to_step.get(step_dir_name) or dir_to_step.get(
            unindexed_step_directory(step_dir_name)
        )
        if link_requires_committed_verification(request.workspace_directory, link):
            rsp = load_verified_response(
                request.workspace_directory / step_dir_name,
                expected_attempt_id=link.attempt_id,
                expected_manifest_sha256=link.manifest_sha256,
                require_success=True,
                require_committed=True,
            )
            if rsp is None:
                raise WorkspaceError(
                    "artifact.corrupt_or_stale",
                    (
                        f"Committed upstream link '{step_dir_name}@{link.attempt_id}' "
                        "failed Head/manifest/response verification."
                    ),
                    category="concurrency",
                )
            if not step_name and rsp.step:
                step_name = rsp.step
        elif not step_name:
            rsp = load_verified_response(
                request.workspace_directory / step_dir_name,
                expected_attempt_id=link.attempt_id,
                expected_manifest_sha256=link.manifest_sha256,
                require_success=True,
                require_committed=False,
            )
            if rsp is not None and rsp.step:
                step_name = rsp.step
            else:
                step_name = unindexed_step_directory(step_dir_name)
        if not step_name:
            step_name = unindexed_step_directory(step_dir_name)
        authoritative = merge_upstream_generations(authoritative, {step_name: link.attempt_id})
    return authoritative


def _write_staged_text_safe(target_path: Path, text: str) -> None:
    """Write staged metadata onto a fresh independent inode using ``dir_fd`` + ``O_NOFOLLOW``."""
    from chipcompiler.data.step.generation_verify import write_staged_bytes_nofollow
    from chipcompiler.engine.storage.generations import GenerationCommitError

    write_staged_bytes_nofollow(
        target_path.parent,
        (target_path.name,),
        text.encode("utf-8"),
        mode=0o644,
        error_cls=GenerationCommitError,
    )


def _attach_d5_arbitration(
    resource_observation: dict | None,
    *,
    attempt_id: str,
    returncode: int | None,
    step_committed: bool,
    cancelled: bool = False,
    child_terminations: list[dict] | None = None,
    diagnostics: tuple[dict[str, object], ...] | list[dict[str, object]] = (),
) -> dict:
    """Compute authoritative ADR-D5 arbitration outcome for a step worker execution (P0-N05, P1-12,
    P0-15).

    Reads the exact canonical observation keys emitted by `resource_observation.py`
    (`oom_kill_delta`, `process_tree_isolated`, `resource_domain_exclusive`,
    `victim_identity_verified`, `evidence_complete`) and incorporates any persisted
    per-invocation child wait-status when an inner tool crashed or was signalled.
    """
    from chipcompiler.engine.step.arbitration import resolve_attempt_outcome
    from chipcompiler.tools.protocol import (
        _CONFIDENCE_RANK,
        _TOOL_RESULT_STATUS_RANK,
        MAX_SAFE_INT,
        _merge_stop_events,
        is_valid_nonneg_safe_int,
        normalize_confidence,
        normalize_termination_exit,
    )

    obs = dict(resource_observation or {})
    # R6-01 / F10: Normalize and isolate ALL child termination records through ONE sanitizer.
    sanitized_terms: list[dict[str, object]] = []
    for raw_term in child_terminations or ():
        clean_term = _sanitize_termination_record(raw_term, attempt_id=attempt_id)
        if clean_term is not None:
            sanitized_terms.append(clean_term)
    scoped_terms: list[dict[str, object]] = sorted(
        sanitized_terms,
        key=lambda t: (
            str(t.get("invocation_id") or ""),
            str(t.get("tool_id") or ""),
            t["raw_returncode"]
            if isinstance(t.get("raw_returncode"), int)
            and not isinstance(t.get("raw_returncode"), bool)
            else 0,
            str(t.get("effective_stop_event_id") or ""),
        ),
    )

    stop_decisions: list[dict] = (
        [
            {
                "event_id": f"stop_cancel_{attempt_id}",
                "reason": "user_cancel",
                "accepted_seq": 1,
                "dispatch_state": "sent",
            }
        ]
        if cancelled
        else []
    )
    domain_candidates: list[tuple[int, str, str]] = []
    structured_tool_result_status: str | None = None
    candidate_rcs: list[int] = []
    if isinstance(returncode, int) and not isinstance(returncode, bool):
        candidate_rcs.append(returncode)

    # Pass 1: Merge all explicit stop_events across all attempt-scoped terminations first so
    # existing event_ids keep their authoritative accepted_seq and reason regardless of order.
    for term in scoped_terms:
        raw_stops = term.get("stop_events")
        if isinstance(raw_stops, list):
            stop_decisions = _merge_stop_events(stop_decisions, raw_stops)

    # Pass 2 (F11 / R10-10): Aggregate ONLY explicitly valid safe accepted_seq ints for implicit
    # timed_out terminations. Preserve an existing event's authoritative sequence when the
    # termination omits accepted_seq; assign a saturated safe fallback sequence strictly after
    # known sequences ONLY for genuinely new events with no sequence evidence anywhere.
    implicit_timeout_ids: set[str] = set()
    implicit_timeout_explicit_seq: dict[str, int] = {}
    for term in scoped_terms:
        if term.get("timed_out") is True:
            inv_id = str(term.get("invocation_id") or "inv")
            ev_id = str(term.get("effective_stop_event_id") or f"stop_timeout_{inv_id}")
            implicit_timeout_ids.add(ev_id)
            term_seq = term.get("accepted_seq")
            if is_valid_nonneg_safe_int(term_seq):
                assert isinstance(term_seq, int)
                prev_seq = implicit_timeout_explicit_seq.get(ev_id)
                implicit_timeout_explicit_seq[ev_id] = (
                    term_seq if prev_seq is None else min(prev_seq, term_seq)
                )

    max_known_seq = 0
    for ev in stop_decisions:
        ev_seq = ev.get("accepted_seq")
        if is_valid_nonneg_safe_int(ev_seq):
            assert isinstance(ev_seq, int)
            if ev_seq > max_known_seq:
                max_known_seq = ev_seq
    for seq_val in implicit_timeout_explicit_seq.values():
        if seq_val > max_known_seq:
            max_known_seq = seq_val

    for ev_id in sorted(implicit_timeout_ids):
        explicit_term_seq = implicit_timeout_explicit_seq.get(ev_id)
        existing_ev = next((s for s in stop_decisions if s.get("event_id") == ev_id), None)
        raw_existing_seq = existing_ev.get("accepted_seq") if existing_ev is not None else None
        existing_seq: int | None = (
            raw_existing_seq if is_valid_nonneg_safe_int(raw_existing_seq) else None
        )
        if existing_seq is not None and explicit_term_seq is not None:
            upgrade_seq = min(existing_seq, explicit_term_seq)
        elif existing_seq is not None:
            upgrade_seq = existing_seq
        elif explicit_term_seq is not None:
            upgrade_seq = explicit_term_seq
        else:
            if max_known_seq < MAX_SAFE_INT:
                max_known_seq += 1
            upgrade_seq = max_known_seq
        raw_existing_reason = existing_ev.get("reason") if existing_ev is not None else None
        existing_reason = (
            raw_existing_reason
            if isinstance(raw_existing_reason, str) and raw_existing_reason
            else "step_timeout"
        )
        stop_decisions = _merge_stop_events(
            stop_decisions,
            [
                {
                    "event_id": ev_id,
                    "reason": existing_reason,
                    "accepted_seq": upgrade_seq,
                    "dispatch_state": "effective",
                }
            ],
        )

    # Guarantee every stop decision passed to D5 arbitration carries a valid safe accepted_seq
    # even if an upstream event omitted accepted_seq or had an out-of-range value stripped.
    for ev in sorted(stop_decisions, key=lambda s: str(s.get("event_id") or "")):
        if not is_valid_nonneg_safe_int(ev.get("accepted_seq")):
            if max_known_seq < MAX_SAFE_INT:
                max_known_seq += 1
            ev["accepted_seq"] = max_known_seq

    for term in scoped_terms:
        raw_code = term.get("domain_failure_code")
        if isinstance(raw_code, str) and raw_code:
            cand_conf = normalize_confidence(term.get("domain_failure_confidence"))
            domain_candidates.append((_CONFIDENCE_RANK[cand_conf], raw_code, cand_conf))
        tr_status = term.get("tool_result_status")
        if (
            isinstance(tr_status, str)
            and tr_status in {"ok", "missing", "invalid", "mismatch"}
            and _TOOL_RESULT_STATUS_RANK.get(tr_status, -1)
            > _TOOL_RESULT_STATUS_RANK.get(structured_tool_result_status or "", -1)
        ):
            structured_tool_result_status = tr_status
        term_rc, _ = normalize_termination_exit(term)
        if term_rc is not None:
            candidate_rcs.append(term_rc)

    for diag in diagnostics or ():
        if isinstance(diag, dict) and _diagnostic_matches_attempt(diag, attempt_id):
            diag_code = diag.get("code")
            if isinstance(diag_code, str) and diag_code:
                cand_conf = normalize_confidence(diag.get("confidence"))
                domain_candidates.append((_CONFIDENCE_RANK[cand_conf], diag_code, cand_conf))

    domain_failure_code: str | None = None
    domain_failure_confidence: str | None = None
    if domain_candidates:
        _, domain_failure_code, domain_failure_confidence = min(
            domain_candidates, key=lambda item: (item[0], item[1], item[2])
        )

    # R6-02: Order-independent deterministic precedence across return codes / signals.
    fatal_native_signals = {4, 6, 7, 8, 11}

    def _rc_rank(rc: int) -> tuple[int, int]:
        if rc < 0:
            sig = -rc
            if sig in fatal_native_signals:
                return (0, sig)
            return (1, sig)
        if rc != 0:
            return (2, rc)
        return (3, 0)

    effective_rc = min(candidate_rcs, key=_rc_rank) if candidate_rcs else returncode
    sig_num = -effective_rc if isinstance(effective_rc, int) and effective_rc < 0 else None
    raw_delta = obs.get("oom_kill_delta")
    if raw_delta is None and "cgroup_oom_kill_delta" in obs:
        raw_delta = obs.get("cgroup_oom_kill_delta")
    oom_delta = (
        raw_delta
        if isinstance(raw_delta, int)
        and not isinstance(raw_delta, bool)
        and 0 <= raw_delta <= 9007199254740991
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
    if structured_tool_result_status is not None:
        exec_facts["structured_tool_result_status"] = structured_tool_result_status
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
    if scoped_terms:
        obs["child_terminations"] = scoped_terms
    return obs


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
    report_upstream_gen_ids: dict[str, str] = {}
    raw_init_upstream = getattr(step, "upstream_generation_ids", None)
    initial_step_upstream: dict[str, str] = (
        {str(k): str(v) for k, v in raw_init_upstream.items() if k and v}
        if isinstance(raw_init_upstream, Mapping)
        else {}
    )
    authoritative_upstream: dict[str, str] = {}
    prev_attempt_env = os.environ.get("ECOS_ATTEMPT_ID")
    try:
        if missing := missing_design_data(request, step, declared_spef=declared_spef):
            raise missing_upstream(request, missing)
        authoritative_upstream = _authoritative_request_upstream(workspace, request)
        flow = flow_factory(workspace)
        workspace._runtime_flow_observer = _ResultFileObserver(result, flush)

        flow.init_db_engine_for_step(step)
        if flow.engine_db is None:
            raise RuntimeError("ECC engine was not initialized")
        initialization_error = getattr(flow.engine_db, "initialization_error", None)
        if initialization_error is not None:
            raise initialization_error

        from chipcompiler.tools.protocol import (
            _TOOL_RESULT_STATUS_RANK,
            StepReport,
            active_attempt_id,
            active_upstream_generations,
            child_termination_collector,
            deduplicate_child_terminations,
            in_step_worker,
            is_valid_nonneg_safe_int,
            normalize_termination_exit,
        )
        from chipcompiler.utility.log import capture_stdio_to_file

        os.environ["ECOS_ATTEMPT_ID"] = request.attempt_id
        with (
            capture_stdio_to_file(step.log.file),
            in_step_worker(),
            active_attempt_id(request.attempt_id),
            active_upstream_generations(authoritative_upstream),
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
                # F05 / R6-01: Reject foreign-attempt StepReports and filter nested diagnostics by
                # attempt_id!
                if raw_outcome.attempt_id and raw_outcome.attempt_id != request.attempt_id:
                    ok = False
                    result["error"] = (
                        f"step {request.step} foreign attempt report: {raw_outcome.attempt_id}"
                    )
                else:
                    ok = raw_outcome.status == "ok"
                    precommitted_gen_id = raw_outcome.committed_generation_id
                    if isinstance(raw_outcome.upstream_generation_ids, Mapping):
                        report_upstream_gen_ids.update(
                            {
                                str(k): str(v)
                                for k, v in raw_outcome.upstream_generation_ids.items()
                                if k and v
                            }
                        )
                    scoped_diags: list[dict[str, object]] = [
                        dict(d)
                        for d in raw_outcome.diagnostics
                        if isinstance(d, Mapping)
                        and _diagnostic_matches_attempt(d, request.attempt_id)
                    ]
                    primary_diag = scoped_diags[0] if scoped_diags else None
                    diag_code = primary_diag.get("code") if isinstance(primary_diag, dict) else None
                    diag_conf = (
                        primary_diag.get("confidence") if isinstance(primary_diag, dict) else None
                    )
                    child_terms: list[dict[str, object]] = []
                    for inv in raw_outcome.invocations:
                        if inv.attempt_id and inv.attempt_id != request.attempt_id:
                            continue
                        trec = (
                            _sanitize_termination_record(
                                inv.termination_record,
                                attempt_id=request.attempt_id,
                                expected_invocation_id=inv.invocation_id or None,
                                allow_untagged_attempt=True,
                            )
                            or {}
                        )
                        scoped_trec_stops = (
                            trec["stop_events"] if isinstance(trec.get("stop_events"), list) else []
                        )
                        eff_id = trec.get("effective_stop_event_id")
                        norm_rc, norm_sig = normalize_termination_exit(
                            trec,
                            raw_returncode=inv.raw_returncode,
                            signal_number=inv.signal_number,
                        )
                        inv_tr = inv.tool_result_status
                        trec_tr = trec.get("tool_result_status")
                        eff_tr = (
                            trec_tr
                            if isinstance(trec_tr, str)
                            and _TOOL_RESULT_STATUS_RANK.get(trec_tr, -1)
                            > _TOOL_RESULT_STATUS_RANK.get(str(inv_tr or ""), -1)
                            else inv_tr
                        )
                        entry: dict[str, object] = {
                            "attempt_id": inv.attempt_id or request.attempt_id,
                            "invocation_id": inv.invocation_id,
                            "tool_id": inv.tool_id,
                            "raw_returncode": norm_rc,
                            "signal_number": norm_sig,
                            "timed_out": bool(inv.timed_out or trec.get("timed_out")),
                            "stop_events": scoped_trec_stops,
                            "effective_stop_event_id": eff_id,
                            "tool_result_status": eff_tr,
                        }
                        obs_exit = trec.get("observed_exit")
                        if isinstance(obs_exit, Mapping):
                            entry["observed_exit"] = dict(obs_exit)
                        if is_valid_nonneg_safe_int(trec.get("accepted_seq")):
                            entry["accepted_seq"] = trec["accepted_seq"]
                        if diag_code is not None:
                            entry["domain_failure_code"] = diag_code
                        if diag_conf is not None:
                            entry["domain_failure_confidence"] = diag_conf
                        child_terms.append(entry)
                    for raw_term in raw_outcome.child_terminations:
                        clean_term = _sanitize_termination_record(
                            raw_term,
                            attempt_id=request.attempt_id,
                        )
                        if clean_term is not None:
                            child_terms.append(clean_term)
                    deduped = deduplicate_child_terminations(
                        child_terms, attempt_id=request.attempt_id
                    )
                    if deduped:
                        result["child_terminations"] = deduped
                    result["step_report_status"] = raw_outcome.status
                    if scoped_diags:
                        result["diagnostics"] = scoped_diags
            else:
                ok = raw_outcome is True
        if collected_terms:
            scoped_collected = [
                clean
                for t in collected_terms
                if (
                    clean := _sanitize_termination_record(
                        t,
                        attempt_id=request.attempt_id,
                    )
                )
                is not None
            ]
            if scoped_collected:
                result["child_terminations"] = deduplicate_child_terminations(
                    [*(result.get("child_terminations") or []), *scoped_collected],
                    attempt_id=request.attempt_id,
                )
        # R6-03 / F10 / R11-01 / R11-08 / R12-01: An already-established fatal native signal,
        # timeout, effective stop, or invalid structured tool result MUST block publication BEFORE
        # check_step_result and Generation commit even if child exited 0 or report status == "ok"!
        fatal_native_signals = {4, 6, 7, 8, 11}
        attempt_terms = [
            clean
            for t in (result.get("child_terminations") or ())
            if (
                clean := _sanitize_termination_record(
                    t,
                    attempt_id=request.attempt_id,
                )
            )
            is not None
        ]
        fatal_sigs: list[int] = []
        for term in attempt_terms:
            norm_rc, norm_sig = normalize_termination_exit(term)
            if norm_sig is not None and norm_sig in fatal_native_signals:
                fatal_sigs.append(norm_sig)
            elif norm_rc is not None and norm_rc < 0 and (-norm_rc) in fatal_native_signals:
                fatal_sigs.append(-norm_rc)
        if fatal_sigs:
            ok = False
            if not result.get("error"):
                result["error"] = (
                    f"step {request.step} child terminated with fatal native signal "
                    f"{min(fatal_sigs)}"
                )
        else:
            for term in attempt_terms:
                eff_stop = term.get("effective_stop_event_id")
                has_stop = (term.get("timed_out") is True) or (
                    isinstance(eff_stop, str) and bool(eff_stop)
                )
                raw_term_stops = term.get("stop_events")
                if not has_stop and isinstance(raw_term_stops, list):
                    has_stop = any(
                        isinstance(ev, dict)
                        and ev.get("dispatch_state")
                        in {"sent", "effective", "blocked_remaining_steps"}
                        for ev in raw_term_stops
                    )
                if has_stop:
                    ok = False
                    if not result.get("error"):
                        result["error"] = f"step {request.step} stopped or timed out"
                    break
                if term.get("tool_result_status") in {"missing", "invalid", "mismatch"}:
                    ok = False
                    if not result.get("error"):
                        result["error"] = (
                            f"step {request.step} tool result status={term['tool_result_status']}"
                        )
                    break
        result["publication_degraded"] = workspace._runtime_publication_degraded
        outputs_complete = ok and flow.check_step_result(workspace_step=step)
        if ok and not outputs_complete:
            ok = False
            if not result.get("error"):
                result["error"] = f"step {request.step} outputs incomplete"
    except (Exception, SystemExit) as exc:
        # Persist any child termination wait-status captured before raising (P0-15 / F10).
        if collected_terms:
            from chipcompiler.tools.protocol import deduplicate_child_terminations

            scoped_collected = [
                clean
                for t in collected_terms
                if (
                    clean := _sanitize_termination_record(
                        t,
                        attempt_id=request.attempt_id,
                    )
                )
                is not None
            ]
            if scoped_collected:
                result["child_terminations"] = deduplicate_child_terminations(
                    [*(result.get("child_terminations") or []), *scoped_collected],
                    attempt_id=request.attempt_id,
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

    # Render optional layout thumbnail BEFORE Generation commit so it is captured atomically inside
    # the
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

    # P0-N04 / P1-N09 / R6-04 / R6-05: Commit authoritative immutable Generation ONCE after ALL
    # validation
    # and optional rendering complete, enforcing strict inode independence & non-suppressed
    # chmod(0o444).
    # Once Head commits, NEVER contradict it if the derived step-dir rsp.json mirror fails!
    if outputs_complete and step.directory:
        committed_pending_response: StepResponse | None = None
        try:
            from chipcompiler.data.handshake.files import serialize_response
            from chipcompiler.data.step.generation_verify import (
                copy_file_to_staging_nofollow,
                write_staged_bytes_nofollow,
            )
            from chipcompiler.engine.storage.generations import (
                ArtifactResolver,
                GenerationCommitError,
                GenerationStore,
            )
            from chipcompiler.tools.protocol import merge_upstream_generations

            step_dir = Path(step.directory)
            pending_response = build_step_response(
                request, step, succeeded=True, declared_spef=declared_spef
            )
            step_upstream = getattr(step, "upstream_generation_ids", None)
            effective_upstream = merge_upstream_generations(
                authoritative_upstream,
                initial_step_upstream,
                step_upstream if isinstance(step_upstream, Mapping) else None,
                report_upstream_gen_ids,
            )
            if precommitted_gen_id is not None and precommitted_gen_id != payload["attempt_id"]:
                raise RuntimeError(
                    f"precommitted generation '{precommitted_gen_id}' does not match "
                    f"attempt_id '{payload['attempt_id']}'"
                )
            if precommitted_gen_id == payload["attempt_id"]:
                gen_store = GenerationStore(step_dir, str(step.name or "step"))
                head = gen_store.read_head()
                if head is None or head.active_generation_id != precommitted_gen_id:
                    raise RuntimeError(
                        f"precommitted generation '{precommitted_gen_id}' missing from "
                        "authoritative Head"
                    )
                verified_manifest = ArtifactResolver(gen_store).verify_head_manifest(head)
                if dict(verified_manifest.upstream_generation_ids) != effective_upstream:
                    raise RuntimeError(
                        f"precommitted generation '{precommitted_gen_id}' upstream provenance "
                        f"{dict(verified_manifest.upstream_generation_ids)!r} does not match "
                        f"expected {effective_upstream!r}"
                    )
                # R11-07: Validate the precommitted generation's immutable rsp.json links against
                # the accepted StepRequest so a precommitted response cannot contradict its manifest
                # or accepted request!
                precommitted_rsp = load_verified_response(
                    step_dir,
                    expected_attempt_id=precommitted_gen_id,
                    expected_manifest_sha256=head.manifest_sha256,
                    expected_step=request.step,
                    require_success=True,
                    require_committed=True,
                )
                if precommitted_rsp is None:
                    raise RuntimeError(
                        f"precommitted generation '{precommitted_gen_id}' missing verified "
                        f"successful {RSP_FILE}"
                    )
                if (
                    precommitted_rsp.tool != request.tool
                    or precommitted_rsp.design_source != request.design_source
                    or dict(precommitted_rsp.upstream) != dict(request.upstream)
                ):
                    raise RuntimeError(
                        f"precommitted generation '{precommitted_gen_id}' {RSP_FILE} provenance "
                        f"(design_source={precommitted_rsp.design_source!r}, "
                        f"upstream={dict(precommitted_rsp.upstream)!r}) does not match accepted "
                        f"request (design_source={request.design_source!r}, "
                        f"upstream={dict(request.upstream)!r})"
                    )
                result["active_generation_id"] = precommitted_gen_id
                result["manifest_sha256"] = head.manifest_sha256
                result["committed"] = True
                committed_pending_response = precommitted_rsp
            else:
                gen_store = GenerationStore(step_dir, str(step.name or "step"))
                staging_dir = gen_store.prepare_staging(payload["attempt_id"])
                # F01 / R8-01: Walk every parent dir component and create/copy every staged file
                # using dir_fd + O_NOFOLLOW + O_CREAT|O_EXCL so parent or leaf symlinks can NEVER
                # mutate or unlink artifacts inside an older immutable Generation!
                out_dir = step_dir / "output"
                if out_dir.is_dir() and not out_dir.is_symlink():
                    for src_file in sorted(out_dir.rglob("*")):
                        if not src_file.is_file() or src_file.is_symlink():
                            continue
                        rel = src_file.relative_to(out_dir)
                        copy_file_to_staging_nofollow(
                            staging_dir,
                            ("output", *rel.parts),
                            src_file,
                            mode=0o444,
                            error_cls=GenerationCommitError,
                        )
                subflow_file = getattr(getattr(step, "subflow", None), "path", None)
                if subflow_file is not None:
                    subflow_path = Path(subflow_file)
                    try:
                        subflow_rel = subflow_path.relative_to(step_dir)
                    except ValueError:
                        subflow_rel = None
                    if (
                        subflow_rel is not None
                        and subflow_rel.parts
                        and not any(
                            (step_dir / Path(*subflow_rel.parts[:idx])).is_symlink()
                            for idx in range(1, len(subflow_rel.parts) + 1)
                        )
                        and subflow_path.is_file()
                    ):
                        copy_file_to_staging_nofollow(
                            staging_dir,
                            subflow_rel.parts,
                            subflow_path,
                            mode=0o644,
                            error_cls=GenerationCommitError,
                        )
                write_staged_bytes_nofollow(
                    staging_dir,
                    (RSP_FILE,),
                    serialize_response(pending_response).encode("utf-8"),
                    mode=0o644,
                    error_cls=GenerationCommitError,
                )
                write_staged_bytes_nofollow(
                    staging_dir,
                    ("commit-pointer.json",),
                    (
                        json.dumps(
                            {
                                "attempt_id": payload["attempt_id"],
                                "step": str(step.name or "step"),
                                "tool": str(step.tool or ""),
                            },
                            sort_keys=True,
                        )
                        + "\n"
                    ).encode("utf-8"),
                    mode=0o644,
                    error_cls=GenerationCommitError,
                )
                commit_res = gen_store.commit_generation(
                    payload["attempt_id"],
                    upstream_generation_ids=effective_upstream or None,
                )
                result["active_generation_id"] = commit_res.generation_id
                result["manifest_sha256"] = commit_res.head.manifest_sha256
                result["committed"] = True
                committed_pending_response = pending_response
        except Exception as commit_exc:
            # Fail closed BEFORE Head commit: NEVER return ok=True or publish succeeded rsp.json!
            ok = False
            outputs_complete = False
            result["committed"] = False
            result["error"] = f"generation commit failed for step {request.step}: {commit_exc}"
            with suppress(OSError):
                write_response(
                    request.directory,
                    build_step_response(
                        request, step, succeeded=False, declared_spef=declared_spef
                    ),
                )
        if committed_pending_response is not None:
            # R6-04: Head is ALREADY durably committed (with staged rsp.json inside Generation).
            # Mirror to step_dir/rsp.json; if this derived mirror write fails, degrade publication
            # WITHOUT flipping committed=False or overwriting rsp.json with FAILED!
            try:
                write_response(request.directory, committed_pending_response)
            except OSError as mirror_exc:
                result["publication_degraded"] = True
                workspace.logger.warning(
                    "[STEP] %s committed generation %s but failed to mirror %s: %s",
                    step.name,
                    result.get("active_generation_id"),
                    RSP_FILE,
                    mirror_exc,
                )
    else:
        result["committed"] = bool(outputs_complete)
        write_response(
            request.directory,
            build_step_response(
                request, step, succeeded=outputs_complete, declared_spef=declared_spef
            ),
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
