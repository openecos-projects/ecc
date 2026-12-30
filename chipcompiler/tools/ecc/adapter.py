"""First-party ecc-tools ToolAdapter (S1 / S4)."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.data.tool.model import ToolManifest
from chipcompiler.runtime.protocol.invocation import InvocationSpec
from chipcompiler.runtime.spi.tool import (
    ExtractionContext,
    ManagedToolRunner,
    PreparedStep,
    ProbeContext,
    ProbeReport,
    StepReport,
    safe_run_extractor,
)
from chipcompiler.tools.ecc.extractor import EccDiagnosticExtractor
from chipcompiler.utility.version import ecc_version


class EccToolAdapter:
    def __init__(self, manifest: ToolManifest) -> None:
        self.manifest = manifest
        self._extractor = EccDiagnosticExtractor()

    def probe(self, runtime: ProbeContext) -> ProbeReport:
        _ = runtime
        try:
            import chipcompiler.tools.ecc as ecc_pkg

            available = bool(ecc_pkg.is_eda_exist())
        except Exception as exc:
            return ProbeReport(available=False, tool_id=self.manifest.tool_id, reason=str(exc))
        return ProbeReport(available, self.manifest.tool_id, tool_version=ecc_version())

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep:
        staging_dir = Path(str(request["staging_dir"]))
        attempt_id = str(request["attempt_id"])
        step_id = str(request["step_id"])
        argv = tuple(str(x) for x in request.get("argv", ()))
        specs: tuple[InvocationSpec, ...] = ()
        if argv:
            specs = (
                InvocationSpec(
                    argv=argv,
                    cwd=staging_dir,
                    step_id=step_id,
                    step_kind=str(request.get("step_kind", step_id)),
                    capability=str(request.get("capability", "routing.detailed@1")),
                    tool_id=self.manifest.tool_id,
                    tool_version=str(request.get("tool_version", ecc_version())),
                    attempt_id=attempt_id,
                    invocation_id=str(request.get("invocation_id", "inv_01")),
                    expects_tool_result_json=True,
                    tool_result_path=staging_dir
                    / "tools"
                    / "main"
                    / "inv_01"
                    / "tool-result.v1.json",
                    quarantine_dir=Path(str(request["quarantine_dir"]))
                    if request.get("quarantine_dir")
                    else None,
                    upstream_generation_ids=dict(inputs.get("upstream_generation_ids", {})),
                ),
            )
        return PreparedStep(
            step_id=step_id,
            step_kind=str(request.get("step_kind", step_id)),
            capability=str(request.get("capability", "routing.detailed@1")),
            tool_id=self.manifest.tool_id,
            staging_dir=staging_dir,
            invocation_specs=specs,
            metadata={"attempt_id": attempt_id},
        )

    def run_workspace_step(
        self,
        *,
        workspace: Any,
        step: Any,
        ecc_module: Any = None,
        runner: ManagedToolRunner | None = None,
    ) -> StepReport:
        """Production SPI entrypoint executing an ECC workspace step via this adapter (P0-N05)."""
        import os

        from chipcompiler.data.workspace.logging import log_workspace_step
        from chipcompiler.runtime.protocol.termination import (
            child_termination_collector,
            deduplicate_child_terminations,
            get_active_attempt_id,
            get_active_upstream_generations,
        )
        from chipcompiler.runtime.spi.tool import active_managed_runner
        from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
        from chipcompiler.tools.ecc import build_step_config, run_step

        managed = runner if runner is not None else ProcessManagedToolRunner()
        step_id = str(getattr(step, "name", "ecc"))
        attempt_id = str(
            get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or f"att_{step_id}"
        )
        expected_upstream = get_active_upstream_generations()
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
                {"upstream_generation_ids": dict(expected_upstream)},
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
            child_terminations=tuple(
                deduplicate_child_terminations(collected_terms, attempt_id=attempt_id)
            ),
            upstream_generation_ids=expected_upstream,
        )

    def execute(self, step: PreparedStep, runner: ManagedToolRunner) -> StepReport:
        invocations = []
        diagnostics = []
        attempt_id = str(step.metadata.get("attempt_id", "att_0"))
        # P0-N05: Required execution tools MUST reject empty invocation_specs rather than succeeding
        # vacuously!
        if not step.invocation_specs:
            return StepReport(
                step_id=step.step_id,
                attempt_id=attempt_id,
                tool_id=self.manifest.tool_id,
                status="failed",
                invocations=(),
                diagnostics=(),
            )
        status = "ok"
        for spec in step.invocation_specs:
            report = runner.invoke(spec)
            invocations.append(report)
            ctx = ExtractionContext(
                step_id=step.step_id,
                attempt_id=attempt_id,
                tool_id=self.manifest.tool_id,
                tool_version=spec.tool_version,
                adapter="ecc",
            )
            diagnostics.extend(
                safe_run_extractor(
                    self._extractor,
                    report,
                    ctx,
                    termination_refs=(report.termination_record["termination_id"],),
                )
            )
            if report.signal_number is not None:
                status = "crashed"
                break
            if report.timed_out:
                status = "timed_out"
                break
            if report.raw_returncode != 0 or report.tool_result_status != "ok":
                status = "failed"
                break
        return StepReport(
            step_id=step.step_id,
            attempt_id=attempt_id,
            tool_id=self.manifest.tool_id,
            status=status,  # type: ignore[arg-type]
            invocations=tuple(invocations),
            diagnostics=tuple(diagnostics),
        )
