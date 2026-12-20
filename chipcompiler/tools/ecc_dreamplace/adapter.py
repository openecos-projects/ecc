"""First-party ecc-dreamplace ToolAdapter wired to 9-predicate persistent CAS GPU->CPU fallback
(P1-N08).
"""

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from chipcompiler.data.tool.model import ToolManifest
from chipcompiler.runtime.protocol.invocation import InvocationSpec
from chipcompiler.runtime.spi.tool import (
    BoundCapabilities,
    ExtractionContext,
    ManagedToolRunner,
    PreparedStep,
    ProbeContext,
    ProbeReport,
    ResolvedFailure,
    StepReport,
    safe_run_extractor,
)
from chipcompiler.tools.ecc_dreamplace.extractor import DreamPlaceDiagnosticExtractor
from chipcompiler.tools.ecc_dreamplace.fallback import (
    DreamPlaceFallbackPolicy,
    PersistentFallbackSlotStore,
)


class DreamPlaceToolAdapter:
    def __init__(self, manifest: ToolManifest) -> None:
        self.manifest = manifest
        self._extractor = DreamPlaceDiagnosticExtractor()
        self._fallback_policy = DreamPlaceFallbackPolicy()

    def probe(self, runtime: ProbeContext) -> ProbeReport:
        _ = runtime
        from chipcompiler.tools.ecc_dreamplace import is_eda_exist

        return ProbeReport(bool(is_eda_exist()), self.manifest.tool_id, tool_version="0.1.0-alpha")

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep:
        staging_dir = Path(str(request["staging_dir"]))
        attempt_id = str(request["attempt_id"])
        step_id = str(request.get("step_id", "placement"))
        argv = tuple(str(x) for x in request.get("argv", ()))
        cpu_fallback_argv = tuple(str(x) for x in request.get("cpu_fallback_argv", ()))
        specs: tuple[InvocationSpec, ...] = ()
        if argv:
            specs = (
                InvocationSpec(
                    argv=argv,
                    cwd=staging_dir,
                    step_id=step_id,
                    step_kind="placement",
                    capability="placement.global@1",
                    tool_id=self.manifest.tool_id,
                    tool_version=str(request.get("tool_version", "0.1.0-alpha")),
                    attempt_id=attempt_id,
                    invocation_id=str(request.get("invocation_id", "inv_01")),
                    backend=str(request.get("backend", "gpu")),
                    seed=int(request.get("seed", 0)),
                    expects_tool_result_json=bool(request.get("expects_tool_result_json", False)),
                    tool_result_path=(
                        Path(str(request["tool_result_path"]))
                        if request.get("tool_result_path")
                        else None
                    ),
                    quarantine_dir=Path(str(request["quarantine_dir"]))
                    if request.get("quarantine_dir")
                    else None,
                    upstream_generation_ids=dict(inputs.get("upstream_generation_ids", {})),
                ),
            )
        return PreparedStep(
            step_id=step_id,
            step_kind="placement",
            capability="placement.global@1",
            tool_id=self.manifest.tool_id,
            staging_dir=staging_dir,
            invocation_specs=specs,
            metadata={
                "attempt_id": attempt_id,
                "root_execution_id": str(request.get("root_execution_id", attempt_id)),
                "cas_state_dir": str(request.get("cas_state_dir", staging_dir / ".cas")),
                "cpu_fallback_argv": cpu_fallback_argv,
                "budget_and_deadline_available": bool(
                    request.get("budget_and_deadline_available", True)
                ),
            },
        )

    def run_workspace_step(
        self,
        *,
        workspace: Any,
        step: Any,
        ecc_module: Any = None,
        runner: ManagedToolRunner | None = None,
    ) -> StepReport:
        """Production SPI entrypoint executing a DreamPlace workspace step via this adapter
        (P0-N05).
        """
        import os

        from chipcompiler.data.workspace.logging import log_workspace_step
        from chipcompiler.runtime.protocol.termination import (
            child_termination_collector,
            deduplicate_child_terminations,
            get_active_attempt_id,
        )
        from chipcompiler.runtime.spi.tool import active_managed_runner
        from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
        from chipcompiler.tools.ecc_dreamplace import build_step_config, run_step

        managed = runner if runner is not None else ProcessManagedToolRunner()
        step_id = str(getattr(step, "name", "place"))
        attempt_id = str(
            get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or f"att_{step_id}"
        )
        explicit_argv = getattr(step, "argv", None)
        if explicit_argv:
            step_dir = Path(
                str(getattr(step, "directory", None) or getattr(workspace, "directory", "."))
            )
            prepared = self.prepare(
                {
                    "staging_dir": str(step_dir),
                    "attempt_id": attempt_id,
                    "step_id": step_id,
                    "argv": list(explicit_argv),
                },
                {"upstream_generation_ids": {}},
            )
            return self.execute(prepared, managed)
        build_step_config(workspace, step)
        log_workspace_step(step, workspace.logger)
        with active_managed_runner(managed), child_termination_collector() as collected_terms:
            ok = run_step(workspace=workspace, step=step, ecc_module=ecc_module) is True
        return StepReport(
            step_id=step_id,
            attempt_id=attempt_id,
            tool_id=self.manifest.tool_id,
            status="ok" if ok else "failed",
            child_terminations=tuple(deduplicate_child_terminations(collected_terms)),
        )

    def execute(self, step: PreparedStep, runner: ManagedToolRunner) -> StepReport:
        attempt_id = str(step.metadata.get("attempt_id", "att_0"))
        if not step.invocation_specs:
            return StepReport(
                step_id=step.step_id,
                attempt_id=attempt_id,
                tool_id=self.manifest.tool_id,
                status="failed",
                invocations=(),
                diagnostics=(),
            )

        invocations = []
        diagnostics = []
        status = "ok"
        active_attempt_id = attempt_id
        root_exec_id = str(step.metadata.get("root_execution_id", attempt_id))
        cas_store = PersistentFallbackSlotStore(
            Path(str(step.metadata.get("cas_state_dir", step.staging_dir / ".cas")))
        )
        cpu_fallback_argv = tuple(step.metadata.get("cpu_fallback_argv") or ())
        budget_ok = bool(step.metadata.get("budget_and_deadline_available", True))

        for spec in step.invocation_specs:
            report = runner.invoke(spec)
            invocations.append(report)
            ctx = ExtractionContext(
                step_id=step.step_id,
                attempt_id=attempt_id,
                tool_id=self.manifest.tool_id,
                tool_version=spec.tool_version,
                adapter="ecc_dreamplace",
            )
            extracted = safe_run_extractor(
                self._extractor,
                report,
                ctx,
                termination_refs=(report.termination_record["termination_id"],),
            )
            diagnostics.extend(extracted)

            if report.signal_number is not None:
                status = "crashed"
                break
            if report.timed_out:
                status = "timed_out"
                break
            if report.raw_returncode != 0:
                # Evaluate strict 9-predicate persistent CAS GPU->CPU fallback (P1-N08)
                tr = report.tool_result if isinstance(report.tool_result, Mapping) else {}
                term = (
                    report.termination_record
                    if isinstance(report.termination_record, Mapping)
                    else {}
                )
                raw_res_events = term.get("resource_events")
                res_events: list[Any] = raw_res_events if isinstance(raw_res_events, list) else []
                kernel_oom_killed = any(
                    isinstance(ev, Mapping)
                    and (ev.get("oom_killed") is True or ev.get("kind") == "oom_kill")
                    for ev in res_events
                ) or bool(term.get("kernel_oom_killed", False))
                available_backends_raw = step.metadata.get("available_backends") or getattr(
                    self.manifest, "backends", ("cpu",)
                )
                available_backends = tuple(str(b) for b in available_backends_raw)
                gpu_init_diag = any(d.get("code") == "tool.gpu_runtime_failed" for d in extracted)
                typed_gpu_failure = gpu_init_diag or (
                    tr.get("exception_type") == "GpuInitFailure"
                    or any(
                        isinstance(o, Mapping) and o.get("rule_id") == "dreamplace.gpu_init_failure"
                        for o in (tr.get("observations") or [])
                    )
                )
                phase = str(
                    tr.get("phase") or ("gpu_initialization" if gpu_init_diag else "placement")
                )
                solver_started = bool(tr.get("solver_started", False))
                slot_key = (root_exec_id, step.step_id, "gpu_to_cpu")

                failure = ResolvedFailure(
                    root_execution_id=root_exec_id,
                    step_id=step.step_id,
                    attempt_id=attempt_id,
                    tool_id=self.manifest.tool_id,
                    phase=phase,
                    solver_started=solver_started,
                    trusted_typed_gpu_failure=typed_gpu_failure and spec.backend == "gpu",
                    independent_native_crash=report.signal_number is not None,
                    kernel_oom_killed=kernel_oom_killed,
                    effective_stop=report.timed_out or bool(term.get("effective_stop_event_id")),
                )
                caps = BoundCapabilities(
                    fallback_already_used=cas_store.is_consumed(slot_key),
                    budget_and_deadline_available=budget_ok,
                    available_backends=available_backends,
                )
                proposal = self._fallback_policy.propose(failure, caps)
                fallback_argv = cpu_fallback_argv or spec.argv
                new_attempt_id = f"{attempt_id}_cpu_fallback"
                if proposal is not None and cas_store.try_acquire_slot(
                    proposal,
                    new_attempt_id=new_attempt_id,
                    original_failure_attempt_id=attempt_id,
                ):
                    # P1-N08: CPU fallback MUST run in a brand-new isolated Attempt staging
                    # directory,
                    # NEVER reusing the failed GPU attempt's staging directory!
                    cpu_staging = step.staging_dir.parent / new_attempt_id
                    cpu_staging.mkdir(parents=True, exist_ok=True)
                    cpu_tool_result = (
                        cpu_staging
                        / "tools"
                        / (spec.pass_id or "main")
                        / f"{spec.invocation_id}_cpu"
                        / "tool-result.v1.json"
                        if spec.tool_result_path is not None
                        else None
                    )
                    cpu_spec = replace(
                        spec,
                        argv=fallback_argv,
                        cwd=cpu_staging,
                        attempt_id=new_attempt_id,
                        invocation_id=f"{spec.invocation_id}_cpu",
                        tool_result_path=cpu_tool_result,
                        backend="cpu",
                        env={**dict(spec.env), "ECOS_BACKEND": "cpu", "CUDA_VISIBLE_DEVICES": ""},
                    )
                    cpu_report = runner.invoke(cpu_spec)
                    invocations.append(cpu_report)
                    active_attempt_id = new_attempt_id
                    if cpu_report.signal_number is not None:
                        status = "crashed"
                        break
                    if cpu_report.timed_out:
                        status = "timed_out"
                        break
                    if cpu_report.raw_returncode == 0:
                        status = "ok"
                        continue
                status = "failed"
                break

        return StepReport(
            step_id=step.step_id,
            attempt_id=active_attempt_id,
            tool_id=self.manifest.tool_id,
            status=status,  # type: ignore[arg-type]
            invocations=tuple(invocations),
            diagnostics=tuple(diagnostics),
        )
