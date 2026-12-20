"""First-party ecc-sizer ToolAdapter with strict multi-pass isolation (SPI-13)."""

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
from chipcompiler.tools.ecc_sizer.extractor import (
    SizerDiagnosticExtractor,
    load_sizer_local_rules,
)


class SizerToolAdapter:
    def __init__(self, manifest: ToolManifest) -> None:
        self.manifest = manifest
        self._extractor = SizerDiagnosticExtractor()

    def probe(self, runtime: ProbeContext) -> ProbeReport:
        _ = runtime
        from chipcompiler.tools.ecc_sizer import is_eda_exist

        ok = bool(is_eda_exist())
        return ProbeReport(ok, self.manifest.tool_id, tool_version="0.1.0-alpha")

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep:
        staging_dir = Path(str(request["staging_dir"]))
        attempt_id = str(request["attempt_id"])
        step_id = str(request.get("step_id", "timing_optimization"))
        passes = request.get("passes") or []
        specs: list[InvocationSpec] = []
        for idx, p in enumerate(passes, start=1):
            pass_id = str(p.get("pass_id", f"pass_{idx}"))
            inv_id = str(p.get("invocation_id", f"inv_{idx:02d}"))
            specs.append(
                InvocationSpec(
                    argv=tuple(str(x) for x in p["argv"]),
                    cwd=staging_dir,
                    step_id=step_id,
                    step_kind="timing_optimization",
                    capability="timing.repair@1",
                    tool_id=self.manifest.tool_id,
                    tool_version=str(request.get("tool_version", "0.1.0-alpha")),
                    attempt_id=attempt_id,
                    invocation_id=inv_id,
                    pass_id=pass_id,
                    expects_tool_result_json=True,
                    tool_result_path=staging_dir
                    / "tools"
                    / pass_id
                    / inv_id
                    / "tool-result.v1.json",
                    quarantine_dir=Path(str(request["quarantine_dir"]))
                    if request.get("quarantine_dir")
                    else None,
                    upstream_generation_ids=dict(inputs.get("upstream_generation_ids", {})),
                )
            )
        return PreparedStep(
            step_id=step_id,
            step_kind="timing_optimization",
            capability="timing.repair@1",
            tool_id=self.manifest.tool_id,
            staging_dir=staging_dir,
            invocation_specs=tuple(specs),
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
        """Production SPI entrypoint executing an ecc-sizer workspace step via ManagedToolRunner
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
        from chipcompiler.tools.ecc_sizer import build_step_config, run_step

        build_step_config(workspace, step)
        log_workspace_step(step, workspace.logger)
        managed = runner if runner is not None else ProcessManagedToolRunner()
        attempt_id = str(
            get_active_attempt_id()
            or os.environ.get("ECOS_ATTEMPT_ID")
            or f"att_{getattr(step, 'name', 'timing_optimization')}"
        )
        with active_managed_runner(managed), child_termination_collector() as collected_terms:
            ok = run_step(workspace=workspace, step=step, ecc_module=ecc_module) is True
        return StepReport(
            step_id=str(getattr(step, "name", "timing_optimization")),
            attempt_id=attempt_id,
            tool_id=self.manifest.tool_id,
            status="ok" if ok else "failed",
            child_terminations=tuple(deduplicate_child_terminations(collected_terms)),
        )

    def execute(self, step: PreparedStep, runner: ManagedToolRunner) -> StepReport:
        """Execute each sizer pass with isolated per-pass tool-result.v1.json.

        SPI-13 / P0-N05: Empty invocation_specs MUST fail; if pass 2 crashes or fails,
        pass 1 artifacts MUST NEVER cause the step to be marked successful.
        """
        local_rules = load_sizer_local_rules()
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
                adapter="ecc_sizer",
                local_rules=local_rules,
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
