"""Run the requested step in the worker and publish its response."""

import json
import os
from collections.abc import Callable, Mapping
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, cast

from chipcompiler.analysis.diagnostics.origin import missing_upstream
from chipcompiler.data.handshake.codec import REQ_FILE, RSP_FILE, load_request
from chipcompiler.data.handshake.messages import StepRequest, StepResponse
from chipcompiler.data.types import (
    LEC_STEP_TOOLS,
    POST_HARDEN_STEPS,
    DesignData,
    StepEnum,
    ToolName,
)
from chipcompiler.data.workspace.layout import EccOutput, YosysStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.diagnostics.core.model import StepDiagnosticError
from chipcompiler.engine.flow.compatibility import migration_hint
from chipcompiler.engine.step.input_bindings import (
    _authoritative_request_upstream,
    bind_design_inputs,
)
from chipcompiler.engine.step.worker.arbitration import (
    _diagnostic_matches_attempt,
    _sanitize_termination_record,
)
from chipcompiler.runtime.protocol.worker import RESULT_SCHEMA_VERSION
from chipcompiler.storage.artifacts.handshake import load_verified_response, write_response
from chipcompiler.storage.generation.reflink import (
    project_generation_to_live,
    unlink_shared_live_artifacts,
)


class _CheckInputs(Protocol):
    def __call__(
        self, request: StepRequest, step: WorkspaceStep, *, declared_spef: Path | None
    ) -> frozenset[DesignData]: ...


class _BuildResponse(Protocol):
    def __call__(
        self,
        request: StepRequest,
        step: WorkspaceStep,
        *,
        succeeded: bool,
        declared_spef: Path | None,
    ) -> StepResponse: ...


@dataclass(frozen=True)
class WorkerOperations:
    """Step-specific operations bound by the worker entry point for each request."""

    build_step: Callable[[Workspace, StepRequest], WorkspaceStep]
    missing_design_data: _CheckInputs
    write_step_parameter_evidence: Callable[[Workspace, WorkspaceStep, Path], bool]
    build_step_response: _BuildResponse


def _write_staged_text_safe(target_path: Path, text: str) -> None:
    """Write staged metadata onto a fresh independent inode using ``dir_fd`` + ``O_NOFOLLOW``."""
    from chipcompiler.storage.generation.store import GenerationCommitError
    from chipcompiler.storage.generation.verify import write_staged_bytes_nofollow

    write_staged_bytes_nofollow(
        target_path.parent,
        (target_path.name,),
        text.encode("utf-8"),
        error_cls=GenerationCommitError,
    )


class _ResultFileObserver:
    def __init__(self, result: dict, flush):
        self._result = result
        self._flush = flush

    def on_subflow_stage(self, _step, subflow_step) -> None:
        self._result["events"].append({"type": "subflow_stage", "subflow_step": dict(subflow_step)})
        self._flush()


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


def run_step_worker(
    payload: dict,
    result: dict,
    flush,
    *,
    operations: WorkerOperations | None = None,
    flow_factory,
    tool_runner,
) -> bool:
    from chipcompiler.replay.capture import clear_capture_environment
    from chipcompiler.storage.workspace import load_workspace

    if operations is None:
        from chipcompiler.params import write_step_parameter_evidence
        from chipcompiler.storage.artifacts.readiness import missing_design_data
        from chipcompiler.storage.artifacts.response import build_step_response

        operations = WorkerOperations(
            build_step=_build_requested_step,
            missing_design_data=missing_design_data,
            write_step_parameter_evidence=write_step_parameter_evidence,
            build_step_response=build_step_response,
        )
    clear_capture_environment()
    result["schema_version"] = RESULT_SCHEMA_VERSION

    request = load_request(Path(payload["step_directory"]))
    if request.attempt_id != payload["attempt_id"]:
        raise RuntimeError(f"{REQ_FILE} belongs to another attempt: {request.attempt_id}")
    if hint := migration_hint(request.step, request.tool):
        raise ValueError(hint)
    workspace = load_workspace(directory=request.workspace_directory, read_only=True)
    if workspace is None:
        raise RuntimeError("load workspace failed")
    workspace.flow.read_only = True
    workspace._runtime_publication_degraded = False
    pins = ExitStack()
    step = None
    declared_spef = getattr(getattr(workspace, "pdk", None), "spef", None)
    collected_terms: list[dict] = []
    precommitted_gen_id: str | None = None
    log_start: os.stat_result | None = None
    placeopt = request.tool == ToolName.PLACEOPT
    recorded: bool | None = None
    report_upstream_gen_ids: dict[str, str] = {}
    authoritative_upstream: dict[str, str] = {}
    prev_attempt_env = os.environ.get("ECOS_ATTEMPT_ID")
    try:
        request = bind_design_inputs(request, pins)
        step = operations.build_step(workspace, request)
        if step.directory:
            unlink_shared_live_artifacts(Path(step.directory))
        raw_init_upstream = getattr(step, "upstream_generation_ids", None)
        initial_step_upstream: dict[str, str] = (
            {str(k): str(v) for k, v in raw_init_upstream.items() if k and v}
            if isinstance(raw_init_upstream, Mapping)
            else {}
        )
        if missing := operations.missing_design_data(request, step, declared_spef=declared_spef):
            raise missing_upstream(request, missing)
        authoritative_upstream = _authoritative_request_upstream(workspace, request)
        flow = flow_factory(workspace)
        workspace._runtime_flow_observer = _ResultFileObserver(result, flush)

        from chipcompiler.runtime.protocol.canonical import _TOOL_RESULT_STATUS_RANK
        from chipcompiler.runtime.protocol.termination import (
            active_attempt_id,
            active_upstream_generations,
            child_termination_collector,
            deduplicate_child_terminations,
            in_step_worker,
            is_valid_nonneg_safe_int,
            normalize_termination_exit,
        )
        from chipcompiler.runtime.spi.tool import StepReport
        from chipcompiler.utility.log import capture_stdio_to_file

        os.environ["ECOS_ATTEMPT_ID"] = request.attempt_id
        with (
            capture_stdio_to_file(step.log.file),
            in_step_worker(),
            active_attempt_id(request.attempt_id),
            active_upstream_generations(authoritative_upstream),
            child_termination_collector() as collected_terms,
        ):
            flow.init_db_engine_for_step(step)
            if flow.engine_db is None:
                raise RuntimeError("ECC engine was not initialized")
            initialization_error = getattr(flow.engine_db, "initialization_error", None)
            if initialization_error is not None:
                raise initialization_error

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

            if request.step == StepEnum.MACRO_PLACEMENT and request.tool == ToolName.ECC:
                from chipcompiler.tools.ecc.builder import uses_placeopt_macro_placement

                placeopt = uses_placeopt_macro_placement(workspace)
            if request.step == StepEnum.ROUTING.value and request.tool == ToolName.ECC.value:
                with suppress(OSError):
                    log_start = os.fstat(1)
            elif placeopt:
                # Resolve reruns before params.json reads the step-local files.
                # PlaceOpt binds its receipt to params.json during execution.
                from chipcompiler.tools.ecc_placeopt.config import write_step_config

                write_step_config(workspace, step)
                recorded = operations.write_step_parameter_evidence(
                    workspace, step, request.directory
                )
            raw_outcome = tool_runner(
                workspace=workspace,
                step=step,
                ecc_module=engine,
                **replay,
            )
            if isinstance(raw_outcome, StepReport):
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
                if (clean := _sanitize_termination_record(t, attempt_id=request.attempt_id))
                is not None
            ]
            if scoped_collected:
                result["child_terminations"] = deduplicate_child_terminations(
                    [*(result.get("child_terminations") or []), *scoped_collected],
                    attempt_id=request.attempt_id,
                )

        fatal_native_signals = {4, 6, 7, 8, 11}
        attempt_terms = [
            clean
            for t in (result.get("child_terminations") or ())
            if (clean := _sanitize_termination_record(t, attempt_id=request.attempt_id)) is not None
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
                        and cast(dict[str, object], ev).get("dispatch_state")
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
        if step is None:
            raise
        if collected_terms:
            from chipcompiler.runtime.protocol.termination import deduplicate_child_terminations

            scoped_collected = [
                clean
                for t in collected_terms
                if (clean := _sanitize_termination_record(t, attempt_id=request.attempt_id))
                is not None
            ]
            if scoped_collected:
                result["child_terminations"] = deduplicate_child_terminations(
                    [*(result.get("child_terminations") or []), *scoped_collected],
                    attempt_id=request.attempt_id,
                )
        result["committed"] = False
        if recorded is None:
            operations.write_step_parameter_evidence(workspace, step, request.directory)
        response = operations.build_step_response(
            request, step, succeeded=False, declared_spef=declared_spef
        )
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
        pins.close()

    if recorded is None:
        recorded = operations.write_step_parameter_evidence(workspace, step, request.directory)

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

    if outputs_complete and step.directory:
        committed_pending_response: StepResponse | None = None
        try:
            from chipcompiler.data.handshake.codec import serialize_response
            from chipcompiler.runtime.protocol.termination import merge_upstream_generations
            from chipcompiler.storage.generation.store import (
                ArtifactResolver,
                GenerationCommitError,
                GenerationStore,
            )
            from chipcompiler.storage.generation.verify import (
                copy_file_to_staging_nofollow,
                write_staged_bytes_nofollow,
            )

            step_dir = Path(step.directory)
            pending_response = operations.build_step_response(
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
                            error_cls=GenerationCommitError,
                        )
                if recorded and log_start is not None and step.log.file is not None:
                    # Optional telemetry must never change the outcome of routing.
                    with suppress(Exception):
                        from chipcompiler.engine.step.worker.parameter_receipt import stage_receipt

                        stage_receipt(
                            step_dir,
                            Path(step.log.file),
                            log_start,
                            request.attempt_id,
                            staging_dir,
                        )
                elif recorded and placeopt:
                    with suppress(OSError, ValueError, RecursionError):
                        from chipcompiler.engine.step.worker.hold_evidence import (
                            stage_placeopt_evidence,
                        )

                        stage_placeopt_evidence(
                            step_dir, staging_dir, request.step, request.attempt_id
                        )
                if request.step == StepEnum.STA.value and request.tool == ToolName.ECC.value:
                    from chipcompiler.tools.ecc.sta_artifacts import stage_sta_evidence

                    stage_sta_evidence(step_dir, staging_dir)
                if step.name in POST_HARDEN_STEPS:
                    from chipcompiler.tools.ecc.post_harden_checklist import (
                        stage_post_harden_evidence,
                    )

                    stage_post_harden_evidence(step_dir, step.name, staging_dir)
                evidence = [getattr(getattr(step, "subflow", None), "path", None)]
                if isinstance(step, YosysStep):
                    from chipcompiler.tools.yosys.artifacts import synthesis_evidence

                    evidence.extend(synthesis_evidence(step))
                for path in evidence:
                    if path is None:
                        continue
                    source = Path(path)
                    if not source.is_relative_to(step_dir):
                        continue
                    parts = source.relative_to(step_dir).parts
                    if (
                        not parts
                        or ".." in parts
                        or any(
                            (step_dir / Path(*parts[:idx])).is_symlink()
                            for idx in range(1, len(parts) + 1)
                        )
                    ):
                        continue
                    if source.is_file():
                        copy_file_to_staging_nofollow(
                            staging_dir, parts, source, error_cls=GenerationCommitError
                        )
                write_staged_bytes_nofollow(
                    staging_dir,
                    (RSP_FILE,),
                    serialize_response(pending_response).encode("utf-8"),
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
                    error_cls=GenerationCommitError,
                )
                commit_res = gen_store.commit_generation(
                    payload["attempt_id"],
                    upstream_generation_ids=effective_upstream or None,
                    keep_uncertain_for_ledger=True,
                )
                result["active_generation_id"] = commit_res.generation_id
                result["manifest_sha256"] = commit_res.head.manifest_sha256
                result["committed"] = True
                committed_pending_response = pending_response
                with suppress(OSError):
                    project_generation_to_live(
                        step_dir, commit_res.generation_dir, commit_res.manifest
                    )
        except Exception as commit_exc:
            ok = False
            outputs_complete = False
            result["committed"] = False
            result["error"] = f"generation commit failed for step {request.step}: {commit_exc}"
            with suppress(OSError):
                write_response(
                    request.directory,
                    operations.build_step_response(
                        request, step, succeeded=False, declared_spef=declared_spef
                    ),
                )
        if committed_pending_response is not None:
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
            operations.build_step_response(
                request, step, succeeded=outputs_complete, declared_spef=declared_spef
            ),
        )
    if not ok and not result.get("error"):
        result["error"] = f"step {request.step} reported failure"
    return ok


def main(run=run_step_worker) -> int:
    """Start the one-shot worker with the supplied request handler."""
    from functools import partial

    import chipcompiler.tools as tools_pkg
    from chipcompiler.engine.flow.runner import EngineFlow
    from chipcompiler.runtime.worker import process as worker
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
    handler = partial(run, flow_factory=EngineFlow, tool_runner=runner_fn)
    return worker.worker_main(handler)
