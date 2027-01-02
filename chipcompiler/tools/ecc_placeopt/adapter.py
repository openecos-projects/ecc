"""PlaceOpt SPI v1. Every native execution is supervised, including fallback."""

import os
import shutil
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from chipcompiler.data.tool.model import ToolManifest
from chipcompiler.data.types import StateEnum, StepEnum, ToolName
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.logging import log_workspace_step
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.diagnostics.core.model import (
    DiagnosticRecord,
    StepDiagnosticError,
    StructuredStepError,
)
from chipcompiler.runtime.protocol.invocation import InvocationReport, InvocationSpec
from chipcompiler.runtime.protocol.termination import (
    child_termination_collector,
    deduplicate_child_terminations,
    get_active_attempt_id,
    get_active_upstream_generations,
)
from chipcompiler.runtime.spi.tool import (
    BoundCapabilities,
    ExtractionContext,
    ManagedToolRunner,
    PreparedStep,
    ProbeContext,
    ProbeReport,
    ResolvedFailure,
    StepReport,
    ToolAdapter,
    active_managed_runner,
    get_active_managed_runner,
    safe_run_extractor,
)
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner, record_invocation
from chipcompiler.storage.generation.store import GenerationStore
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.utility.json import json_read_strict
from chipcompiler.utility.path import require_path

from .artifacts import publish_outputs
from .builder import build_step_config
from .config import (
    step_config_path,
    step_optimization_config_path,
    write_step_config,
)
from .extractor import PlaceOptDiagnosticExtractor, load_placeopt_local_rules
from .fallback import (
    PersistentFallbackSlotStore,
    PlaceOptFallbackPolicy,
    cpu_arguments,
    cpu_staging_dir,
)
from .modes import (
    CAPABILITIES,
    PlaceOptInvocationPlan,
    build_invocation_plan,
    is_no_clock_workspace,
    uses_timing_scenarios,
)
from .scenarios import ScenarioInputs, build_scenario_inputs
from .utility import (
    find_placeopt_binary,
    probe_capabilities,
    query_version,
    sanitized_subprocess_env,
)

if TYPE_CHECKING:
    from chipcompiler.tools.ecc.module import ECCToolsModule


def _failure(spec: InvocationSpec, report: InvocationReport, root: str) -> ResolvedFailure:
    result = report.tool_result or {}
    term = report.termination_record
    oom = any(
        isinstance(event, Mapping)
        and (event.get("oom_killed") is True or event.get("kind") == "oom_kill")
        for event in term.get("resource_events") or ()
    )
    typed = result.get("exception_type") == "GpuInitFailure" or any(
        isinstance(obs, Mapping)
        and obs.get("rule_id") in {"placeopt.gpu.init_failure", "placeopt.gpu_init_failure"}
        for obs in result.get("observations") or ()
    )
    raw_started = result.get("solver_started")
    solver_started = not (raw_started is False or (type(raw_started) is int and raw_started == 0))
    return ResolvedFailure(
        root_execution_id=root,
        step_id=spec.step_id,
        attempt_id=spec.attempt_id,
        tool_id=spec.tool_id,
        backend=spec.backend,
        phase=str(result.get("phase") or ""),
        solver_started=solver_started,
        trusted_typed_gpu_failure=typed and spec.backend == "gpu",
        independent_native_crash=report.signal_number is not None
        or report.raw_crash_fact is not None
        or bool(term.get("independent_native_crash")),
        kernel_oom_killed=oom or bool(term.get("kernel_oom_killed")),
        effective_stop=report.timed_out
        or bool(term.get("effective_stop_event_id"))
        or bool(term.get("effective_stop")),
    )


def _retry_spec(
    step: PreparedStep, spec: InvocationSpec, report: InvocationReport
) -> InvocationSpec | None:
    if spec.backend != "gpu" or report.tool_result_status in {"missing", "invalid"}:
        return None
    if any(
        (spec.cwd / name).is_file() and (spec.cwd / name).stat().st_size > 0
        for name in ("out.def", "out.v")
    ):
        return None
    meta = step.metadata
    root = str(meta.get("root_execution_id", spec.attempt_id))
    store = PersistentFallbackSlotStore(
        Path(meta.get("cas_state_dir", step.staging_dir.parent / ".cas"))
    )
    caps = BoundCapabilities(
        fallback_already_used=store.is_consumed((root, step.step_id, "gpu_to_cpu")),
        budget_and_deadline_available=meta.get("budget_and_deadline_available", True) is True,
        available_backends=tuple(meta.get("available_backends", ("cpu",))),
    )
    proposal = PlaceOptFallbackPolicy().propose(_failure(spec, report, root), caps)
    if proposal is None:
        return None
    staging = cpu_staging_dir(step.staging_dir, spec.attempt_id)
    if not store.try_acquire_slot(
        proposal, new_attempt_id=staging.name, original_failure_attempt_id=spec.attempt_id
    ):
        return None
    staging.mkdir(parents=True, exist_ok=False)
    argv = tuple(meta.get("cpu_fallback_argv") or (*spec.argv, "--set", "gpu=0"))
    invocation = f"{spec.invocation_id}_cpu"
    result_path = (
        staging / "tools" / (spec.pass_id or "main") / invocation / "tool-result.v1.json"
        if spec.tool_result_path
        else None
    )
    # A worker owns one generation. Its two invocations must stay correlated to
    # that generation for both termination records and the parameter receipt.
    attempt = spec.attempt_id if get_active_attempt_id() == spec.attempt_id else staging.name
    return replace(
        spec,
        cwd=staging,
        attempt_id=attempt,
        invocation_id=invocation,
        backend="cpu",
        argv=cpu_arguments(argv, spec.cwd, staging),
        tool_result_path=result_path,
        log_dir=spec.log_dir.with_name(spec.log_dir.name + "_cpu") if spec.log_dir else None,
        env={**spec.env, "CUDA_VISIBLE_DEVICES": "", "ECOS_BACKEND": "cpu"},
    )


_Status = Literal["ok", "failed", "crashed", "timed_out", "cancelled", "violated"]


def _status(spec: InvocationSpec, report: InvocationReport, rc: int) -> _Status:
    if report.timed_out:
        return "timed_out"
    if report.signal_number is not None or rc < 0 or report.raw_crash_fact is not None:
        return "crashed"
    if report.termination_record.get("effective_stop_event_id"):
        return "cancelled"
    if spec.expects_tool_result_json and report.tool_result_status in {
        "missing",
        "invalid",
        "not_expected",
    }:
        return "violated"
    if rc != 0 or report.raw_returncode != 0:
        return "failed"
    if spec.expects_tool_result_json and report.tool_result_status != "ok":
        return "violated"
    return "ok"


class PlaceOptToolAdapter:
    def __init__(self, manifest: ToolManifest) -> None:
        self.manifest = manifest
        self._extractor = PlaceOptDiagnosticExtractor()
        self._rules = load_placeopt_local_rules()

    def probe(self, runtime: ProbeContext) -> ProbeReport:
        binary = find_placeopt_binary()
        if not binary:
            return ProbeReport(
                available=False, tool_id=self.manifest.tool_id, reason="ecc-placeopt not found"
            )
        return ProbeReport(
            available=True,
            tool_id=self.manifest.tool_id,
            tool_version=query_version(binary),
            binary_path=str(binary),
        )

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep:
        staging = Path(request["staging_dir"])
        attempt = str(request["attempt_id"])
        step_id = str(request.get("step_id", StepEnum.PLACEMENT.value))
        kind = str(request.get("step_kind", step_id))
        capability = str(request.get("capability") or CAPABILITIES.get(kind, "placement.global@1"))
        backend = str(
            request.get("backend", "gpu" if capability.startswith("placement.") else "cpu")
        )
        version = str(request.get("tool_version", "unknown"))
        argv = tuple(map(str, request.get("argv", ())))
        tool_result = request.get("tool_result_path")
        if not tool_result and request.get("expects_tool_result_json"):
            tool_result = staging / "tool-result.v1.json"
        specs: tuple[InvocationSpec, ...] = ()
        if argv:
            specs = (
                InvocationSpec(
                    argv=argv,
                    cwd=staging,
                    step_id=step_id,
                    step_kind=kind,
                    capability=capability,
                    tool_id=ToolName.PLACEOPT.value,
                    tool_version=version,
                    attempt_id=attempt,
                    invocation_id=str(request.get("invocation_id", "inv_01")),
                    pass_id="main",
                    backend=backend,
                    seed=int(request.get("seed", 0)),
                    threads=int(request.get("threads", 1)),
                    timeout_sec=request.get("timeout_sec"),
                    env=sanitized_subprocess_env(
                        extra_env={**request.get("env", {}), "ECOS_BACKEND": backend}
                    ),
                    inherit_env=False,
                    tool_result_path=Path(tool_result) if tool_result else None,
                    expects_tool_result_json=tool_result is not None,
                    log_dir=Path(request["log_dir"]) if request.get("log_dir") else None,
                    quarantine_dir=Path(request["quarantine_dir"])
                    if request.get("quarantine_dir")
                    else None,
                    upstream_generation_ids=dict(inputs.get("upstream_generation_ids", {})),
                ),
            )
        return PreparedStep(
            step_id=step_id,
            step_kind=kind,
            capability=capability,
            tool_id=self.manifest.tool_id,
            staging_dir=staging,
            invocation_specs=specs,
            metadata={
                "attempt_id": attempt,
                "root_execution_id": request.get("root_execution_id", attempt),
                "cas_state_dir": request.get("cas_state_dir", staging.parent / ".cas"),
                "available_backends": request.get("available_backends", ("cpu", "gpu")),
                "budget_and_deadline_available": request.get("budget_and_deadline_available", True),
                "cpu_fallback_argv": tuple(map(str, request.get("cpu_fallback_argv", ()))),
            },
        )

    def execute(self, step: PreparedStep, runner: ManagedToolRunner) -> StepReport:
        reports: list[InvocationReport] = []
        diagnostics: list[DiagnosticRecord] = []
        attempt = str(step.metadata.get("attempt_id", ""))
        status: _Status = "failed"
        for original in step.invocation_specs:
            spec = original
            while True:
                spec.cwd.mkdir(parents=True, exist_ok=True)
                report = runner.invoke(spec)
                rc = record_invocation(spec, report)
                reports.append(report)
                attempt = spec.attempt_id
                term_id = report.termination_record.get("termination_id")
                ctx = ExtractionContext(
                    step_id=step.step_id,
                    attempt_id=attempt,
                    tool_id=spec.tool_id,
                    tool_version=spec.tool_version,
                    adapter=self.manifest.distribution,
                    local_rules=self._rules,
                )
                extracted = safe_run_extractor(
                    self._extractor, report, ctx, termination_refs=(term_id,) if term_id else ()
                )
                diagnostics.extend(extracted)
                status = _status(spec, report, rc)
                if any(d.get("code") == "tool.protocol_violation" for d in extracted):
                    status = "violated" if status in {"ok", "failed"} else status
                if status != "failed" or spec is not original:
                    break
                retry = _retry_spec(step, spec, report)
                if retry is None:
                    break
                spec = retry
            if status != "ok":
                break
        return StepReport(
            step_id=step.step_id,
            attempt_id=attempt,
            tool_id=self.manifest.tool_id,
            status=status,
            invocations=tuple(reports),
            diagnostics=tuple(diagnostics),
        )

    def run_workspace_step(
        self,
        *,
        workspace: Workspace,
        step: EccStep,
        ecc_module: "ECCToolsModule | None" = None,
        runner: ManagedToolRunner | None = None,
    ) -> StepReport:
        managed = (
            runner
            or get_active_managed_runner()
            or ProcessManagedToolRunner(stdin_devnull=True, mirror_log_path=step.log.file)
        )
        with active_managed_runner(managed), child_termination_collector() as terms:
            build_step_config(workspace, step)
            log_workspace_step(step, workspace.logger)
            report = execute_workspace_step(self, workspace, step, ecc_module)
        return replace(report, child_terminations=tuple(deduplicate_child_terminations(terms)))


def _winning_plan(
    plan: PlaceOptInvocationPlan, attempt: str, report: StepReport
) -> PlaceOptInvocationPlan:
    # Workspace plans contain a single invocation, plus at most one CPU retry.
    if len(report.invocations) == 1:
        return plan
    cpu = cpu_staging_dir(plan.scratch_dir, attempt)
    return replace(
        plan,
        backend="cpu",
        scratch_dir=cpu,
        argv=cpu_arguments(plan.cpu_fallback_argv, plan.scratch_dir, cpu),
        raw_output_def=cpu / plan.raw_output_def.name,
        raw_output_verilog=cpu / plan.raw_output_verilog.name,
        telemetry_path=cpu / plan.telemetry_path.name,
        ppa_path=cpu / plan.ppa_path.name,
        progress_jsonl_path=(
            cpu / plan.progress_jsonl_path.name if plan.progress_jsonl_path is not None else None
        ),
        clock_tree_out_dir=(
            cpu / plan.clock_tree_out_dir.name if plan.clock_tree_out_dir is not None else None
        ),
        effective_params={**plan.effective_params, "gpu": 0},
    )


_RUN_STAGES: dict[str, str] = {
    StepEnum.PLACEMENT: EccSubFlowEnum.run_placement.value,
    StepEnum.CTS: EccSubFlowEnum.run_CTS.value,
    StepEnum.ROUTING: EccSubFlowEnum.run_routing.value,
}


def execute_workspace_step(
    adapter: ToolAdapter, workspace: Workspace, step: EccStep, ecc_module: "ECCToolsModule | None"
) -> StepReport:
    worker_attempt = get_active_attempt_id() or os.getenv("ECOS_ATTEMPT_ID")
    attempt = worker_attempt or uuid4().hex
    binary = find_placeopt_binary()
    caps = probe_capabilities(binary)
    directory = require_path(step.directory, "PlaceOpt step")
    no_clock = is_no_clock_workspace(workspace)
    native_route = step.name == StepEnum.ROUTING and no_clock and not caps.supports_clock_policy
    if binary is None and not native_route:
        raise StepDiagnosticError(
            StructuredStepError(
                code="tool.not_available",
                message="Install ecc-placeopt or set ECC_PLACEOPT_BINARY",
                kind="tool_error",
            )
        )
    placement = step_config_path(workspace, step)
    optimization = step_optimization_config_path(workspace, step)
    if not placement.is_file() or not optimization.is_file():
        write_step_config(workspace, step)
    opt = json_read_strict(optimization)
    scenarios = (
        build_scenario_inputs(workspace, step, opt, capabilities=caps)
        if not native_route and uses_timing_scenarios(step.name, no_clock=no_clock)
        else ScenarioInputs()
    )
    plan = build_invocation_plan(
        workspace,
        step,
        binary=binary or "ecc-placeopt",
        placement_config=placement,
        optimization_config=opt,
        scenarios=scenarios,
        capabilities=caps,
        macro_tcl=workspace.config.get("macro_location"),
    )
    if plan.use_native_ecc_router:
        from chipcompiler.tools.ecc import runner as ecc_runner

        ok = ecc_runner.run_routing(workspace=workspace, step=step, ecc_module=ecc_module)
        return StepReport(step.name, attempt, ToolName.PLACEOPT.value, "ok" if ok else "failed")

    capture = os.environ.get("ECC_REPLAY_CAPTURE_DIR")
    if capture and not (Path(capture) / "native-input.json").is_file():
        from chipcompiler.replay.capture import capture_native, capture_step_database

        if ecc_module is not None:
            capture_native(ecc_module, final=False)
        else:
            capture_step_database(workspace, step, final=False)
    sub_flow = None
    if step.name in _RUN_STAGES and step.subflow.path is not None:
        sub_flow = EccSubFlow(workspace=workspace, workspace_step=step)
        sub_flow.update_step(EccSubFlowEnum.load_data.value, StateEnum.Success)

    plan.scratch_dir.mkdir(parents=True, exist_ok=False)
    try:
        active_runner = get_active_managed_runner()
        tool_result_path = None
        if worker_attempt and active_runner is not None:
            tool_result_path = GenerationStore(directory, step.name).tool_result_path(
                attempt, "main", "inv_01"
            )
        elif caps.ecc_tools_placeopt_api_version >= 2:
            tool_result_path = plan.scratch_dir / "tool-result.v1.json"
        # ecc-placeopt already measures elapsed time from ECC_REPLAY_START_NS;
        # clear any inherited offset so startup duration is never double-counted.
        if os.environ.get("ECC_REPLAY_START_NS"):
            os.environ.pop("ECC_REPLAY_OFFSET_NS", None)
        prepared = adapter.prepare(
            {
                "staging_dir": plan.scratch_dir,
                "attempt_id": attempt,
                "step_id": step.name,
                "root_execution_id": os.getenv("ECOS_ROOT_EXECUTION_ID") or attempt,
                "cas_state_dir": workspace.directory / ".cas" / ToolName.PLACEOPT.value,
                "tool_version": caps.version,
                "backend": plan.backend,
                "capability": plan.capability,
                "argv": plan.argv,
                "cpu_fallback_argv": plan.cpu_fallback_argv,
                "threads": plan.effective_params["num_threads"],
                "seed": plan.effective_params.get("random_seed", 0),
                "tool_result_path": tool_result_path,
                "log_dir": directory / "log" / attempt,
            },
            {"upstream_generation_ids": get_active_upstream_generations()},
        )
        active_runner = active_runner or ProcessManagedToolRunner(
            stdin_devnull=True, mirror_log_path=step.log.file
        )
        if sub_flow is not None:
            sub_flow.update_step(_RUN_STAGES[step.name], StateEnum.Ongoing)
        run_info = None
        try:
            report = adapter.execute(prepared, active_runner)
            if report.status != "ok":
                return report
            selected = _winning_plan(plan, attempt, report)
            run_info = {
                "backend": selected.backend,
                "sta_backend": selected.effective_params.get("sta_backend", ""),
            }
        finally:
            if sub_flow is not None:
                sub_flow.update_step(
                    _RUN_STAGES[step.name],
                    StateEnum.Success if run_info is not None else StateEnum.Incomplete,
                    info=run_info,
                )
        if not publish_outputs(
            workspace, step, ecc_module, selected, report, caps.version, subflow=sub_flow
        ):
            return replace(report, status="failed")
        return report
    finally:
        if plan.scratch_dir.exists():
            shutil.rmtree(plan.scratch_dir)
        fallback = cpu_staging_dir(plan.scratch_dir, attempt)
        if fallback.exists():
            shutil.rmtree(fallback)
        parent = plan.scratch_dir.parent
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
