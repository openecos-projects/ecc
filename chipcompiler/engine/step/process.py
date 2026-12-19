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
    """Reject any stop event explicitly bound to a foreign attempt_id or invocation_id (F10)."""
    if not isinstance(ev, Mapping):
        return False
    ev_att = ev.get("attempt_id")
    if isinstance(ev_att, str) and ev_att and ev_att != attempt_id:
        return False
    ev_inv = ev.get("invocation_id")
    return not (invocation_id and isinstance(ev_inv, str) and ev_inv and ev_inv != invocation_id)


def _sanitize_termination_record(
    raw_term: object,
    *,
    attempt_id: str,
    expected_invocation_id: str | None = None,
    allow_untagged_attempt: bool = False,
) -> dict[str, object] | None:
    """Validate attempt & invocation identity (top-level + nested ``runtime_identity``), filter
    foreign stop events, and clear dangling ``effective_stop_event_id`` references (F10).
    """
    if not isinstance(raw_term, Mapping):
        return None
    top_att = raw_term.get("attempt_id")
    rt = raw_term.get("runtime_identity")
    rt_map = rt if isinstance(rt, Mapping) else None
    rt_att = rt_map.get("attempt_id") if rt_map is not None else None

    if isinstance(top_att, str) and top_att and top_att != attempt_id:
        return None
    if isinstance(rt_att, str) and rt_att and rt_att != attempt_id:
        return None
    has_matching_att = (top_att == attempt_id) or (rt_att == attempt_id)
    if not allow_untagged_attempt and not has_matching_att:
        return None

    top_inv = raw_term.get("invocation_id")
    rt_inv = rt_map.get("invocation_id") if rt_map is not None else None
    norm_top_inv = top_inv if isinstance(top_inv, str) and top_inv else None
    norm_rt_inv = rt_inv if isinstance(rt_inv, str) and rt_inv else None
    if norm_top_inv is not None and norm_rt_inv is not None and norm_top_inv != norm_rt_inv:
        return None
    resolved_inv = norm_top_inv or norm_rt_inv
    if (
        expected_invocation_id
        and resolved_inv is not None
        and resolved_inv != expected_invocation_id
    ):
        return None

    cleaned: dict[str, object] = dict(raw_term)
    cleaned["attempt_id"] = attempt_id
    if resolved_inv is not None and not norm_top_inv:
        cleaned["invocation_id"] = resolved_inv

    raw_stops = cleaned.get("stop_events")
    foreign_ev_ids: set[str] = set()
    kept_ev_ids: set[str] = set()
    scoped_stops: list[dict[str, object]] = []
    has_nonempty_raw_stops = False
    if isinstance(raw_stops, list):
        has_nonempty_raw_stops = len(raw_stops) > 0
        for ev in raw_stops:
            if _stop_event_matches_attempt(ev, attempt_id, invocation_id=resolved_inv):
                ev_copy = dict(ev)
                scoped_stops.append(ev_copy)
                ev_id = ev_copy.get("event_id")
                if isinstance(ev_id, str) and ev_id:
                    kept_ev_ids.add(ev_id)
            elif isinstance(ev, Mapping):
                ev_id = ev.get("event_id")
                if isinstance(ev_id, str) and ev_id:
                    foreign_ev_ids.add(ev_id)
        cleaned["stop_events"] = scoped_stops

    raw_eff_id = cleaned.get("effective_stop_event_id")
    if (
        isinstance(raw_eff_id, str)
        and raw_eff_id
        and (
            raw_eff_id in foreign_ev_ids
            or (has_nonempty_raw_stops and raw_eff_id not in kept_ev_ids)
        )
    ):
        cleaned["effective_stop_event_id"] = None
    return cleaned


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
        _merge_stop_events,
        normalize_confidence,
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

    # Pass 2 (F11): Aggregate ONLY explicitly valid accepted_seq ints for implicit timed_out
    # terminations. Preserve an existing event's authoritative sequence when the termination
    # omits accepted_seq; assign a fallback sequence strictly after known sequences ONLY for
    # genuinely new events with no sequence evidence anywhere.
    implicit_timeout_ids: set[str] = set()
    implicit_timeout_explicit_seq: dict[str, int] = {}
    for term in scoped_terms:
        if term.get("timed_out") is True:
            inv_id = str(term.get("invocation_id") or "inv")
            ev_id = str(term.get("effective_stop_event_id") or f"stop_timeout_{inv_id}")
            implicit_timeout_ids.add(ev_id)
            term_seq = term.get("accepted_seq")
            if isinstance(term_seq, int) and not isinstance(term_seq, bool) and term_seq >= 0:
                prev_seq = implicit_timeout_explicit_seq.get(ev_id)
                implicit_timeout_explicit_seq[ev_id] = (
                    term_seq if prev_seq is None else min(prev_seq, term_seq)
                )

    max_known_seq = 0
    for ev in stop_decisions:
        ev_seq = ev.get("accepted_seq")
        if isinstance(ev_seq, int) and not isinstance(ev_seq, bool) and ev_seq > max_known_seq:
            max_known_seq = ev_seq
    for seq_val in implicit_timeout_explicit_seq.values():
        if seq_val > max_known_seq:
            max_known_seq = seq_val

    for ev_id in sorted(implicit_timeout_ids):
        explicit_term_seq = implicit_timeout_explicit_seq.get(ev_id)
        existing_ev = next((s for s in stop_decisions if s.get("event_id") == ev_id), None)
        raw_existing_seq = existing_ev.get("accepted_seq") if existing_ev is not None else None
        existing_seq = (
            raw_existing_seq
            if isinstance(raw_existing_seq, int)
            and not isinstance(raw_existing_seq, bool)
            and raw_existing_seq >= 0
            else None
        )
        if existing_seq is not None and explicit_term_seq is not None:
            upgrade_seq = min(existing_seq, explicit_term_seq)
        elif existing_seq is not None:
            upgrade_seq = existing_seq
        elif explicit_term_seq is not None:
            upgrade_seq = explicit_term_seq
        else:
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
        child_rc = term.get("raw_returncode")
        if isinstance(child_rc, int) and not isinstance(child_rc, bool):
            candidate_rcs.append(child_rc)
        else:
            child_sig = term.get("signal_number")
            if isinstance(child_sig, int) and not isinstance(child_sig, bool) and child_sig > 0:
                candidate_rcs.append(-child_sig)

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
            in_step_worker,
        )
        from chipcompiler.utility.log import capture_stdio_to_file

        os.environ["ECOS_ATTEMPT_ID"] = request.attempt_id
        with (
            capture_stdio_to_file(step.log.file),
            in_step_worker(),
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
                        entry: dict[str, object] = {
                            "attempt_id": inv.attempt_id or request.attempt_id,
                            "invocation_id": inv.invocation_id,
                            "tool_id": inv.tool_id,
                            "raw_returncode": inv.raw_returncode,
                            "signal_number": inv.signal_number,
                            "timed_out": inv.timed_out,
                            "stop_events": scoped_trec_stops,
                            "effective_stop_event_id": eff_id,
                            "tool_result_status": inv.tool_result_status,
                        }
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
                    deduped = deduplicate_child_terminations(child_terms)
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
                    [*(result.get("child_terminations") or []), *scoped_collected]
                )
        # R6-03 / F10: An already-established timeout / effective stop / invalid structured tool
        # result MUST block publication BEFORE check_step_result and Generation commit even if
        # child exited 0!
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
        for term in attempt_terms:
            has_stop = bool(term.get("timed_out")) or bool(term.get("effective_stop_event_id"))
            raw_term_stops = term.get("stop_events")
            if not has_stop and isinstance(raw_term_stops, list):
                has_stop = any(
                    isinstance(ev, dict)
                    and ev.get("dispatch_state") in {"sent", "effective", "blocked_remaining_steps"}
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
                    [*(result.get("child_terminations") or []), *scoped_collected]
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
                result["active_generation_id"] = precommitted_gen_id
                result["manifest_sha256"] = head.manifest_sha256
                result["committed"] = True
                committed_pending_response = pending_response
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
                subflow_file = step_dir / "subflow.json"
                if subflow_file.is_file() and not subflow_file.is_symlink():
                    copy_file_to_staging_nofollow(
                        staging_dir,
                        ("subflow.json",),
                        subflow_file,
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
