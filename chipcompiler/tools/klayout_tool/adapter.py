"""Third-party KLayout ToolAdapter (ECC-side only; zero upstream edits)."""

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
from chipcompiler.tools.klayout_tool.cli import active_klayout_step, step_capability
from chipcompiler.tools.klayout_tool.extractor import KLayoutDiagnosticExtractor


class KLayoutToolAdapter:
    def __init__(self, manifest: ToolManifest) -> None:
        self.manifest = manifest
        self._extractor = KLayoutDiagnosticExtractor()

    def probe(self, runtime: ProbeContext) -> ProbeReport:
        _ = runtime
        from chipcompiler.tools.klayout_tool import is_eda_exist

        return ProbeReport(bool(is_eda_exist()), self.manifest.tool_id)

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep:
        staging_dir = Path(str(request["staging_dir"]))
        attempt_id = str(request["attempt_id"])
        step_id = str(request.get("step_id", "gds_preview"))
        argv = tuple(str(x) for x in request.get("argv", ()))
        specs: tuple[InvocationSpec, ...] = ()
        if argv:
            specs = (
                InvocationSpec(
                    argv=argv,
                    cwd=staging_dir,
                    step_id=step_id,
                    step_kind=step_id,
                    capability=step_capability(step_id),
                    tool_id=self.manifest.tool_id,
                    tool_version=str(request.get("tool_version", "unknown")),
                    attempt_id=attempt_id,
                    invocation_id=str(request.get("invocation_id", "inv_01")),
                    quarantine_dir=Path(str(request["quarantine_dir"]))
                    if request.get("quarantine_dir")
                    else None,
                    upstream_generation_ids=dict(inputs.get("upstream_generation_ids", {})),
                ),
            )
        return PreparedStep(
            step_id=step_id,
            step_kind=step_id,
            capability=step_capability(step_id),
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
        """Production SPI entrypoint executing a KLayout workspace step via ManagedToolRunner
        (P0-N05).
        """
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
        from chipcompiler.tools.klayout_tool import build_step_config, run_step

        build_step_config(workspace, step)
        log_workspace_step(step, workspace.logger)
        managed = runner if runner is not None else ProcessManagedToolRunner()
        step_id = str(getattr(step, "name", "gds_preview"))
        with (
            active_klayout_step(step_id),
            active_managed_runner(managed),
            child_termination_collector() as collected_terms,
        ):
            ok = run_step(workspace=workspace, step=step, ecc_module=ecc_module) is True
        return StepReport(
            step_id=step_id,
            upstream_generation_ids=get_active_upstream_generations(),
            attempt_id=str(get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or "att_0"),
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
        for spec in step.invocation_specs:
            report = runner.invoke(spec)
            invocations.append(report)
            ctx = ExtractionContext(
                step_id=step.step_id,
                attempt_id=attempt_id,
                tool_id=self.manifest.tool_id,
                tool_version=spec.tool_version,
                adapter="klayout_tool",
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
            if report.raw_returncode != 0:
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
