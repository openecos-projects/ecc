"""Third-party Kepler-Formal ToolAdapter (ECC-side only; zero upstream edits)."""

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
from chipcompiler.tools.kepler_formal.extractor import (
    KeplerFormalDiagnosticExtractor,
    classify_kepler_formal_output,
)


class KeplerFormalToolAdapter:
    def __init__(self, manifest: ToolManifest) -> None:
        self.manifest = manifest
        self._extractor = KeplerFormalDiagnosticExtractor()

    def probe(self, runtime: ProbeContext) -> ProbeReport:
        _ = runtime
        from chipcompiler.tools.kepler_formal import is_eda_exist

        return ProbeReport(bool(is_eda_exist()), self.manifest.tool_id)

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep:
        staging_dir = Path(str(request["staging_dir"]))
        attempt_id = str(request["attempt_id"])
        step_id = str(request.get("step_id", "post_route_lec"))
        argv = tuple(str(x) for x in request.get("argv", ()))
        specs: tuple[InvocationSpec, ...] = ()
        if argv:
            specs = (
                InvocationSpec(
                    argv=argv,
                    cwd=staging_dir,
                    step_id=step_id,
                    step_kind="lec",
                    capability="verification.lec@1",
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
            step_kind="lec",
            capability="verification.lec@1",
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
        """Production SPI entrypoint executing a Kepler Formal workspace step via ManagedToolRunner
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
        from chipcompiler.tools.kepler_formal import build_step_config, run_step

        build_step_config(workspace, step)
        log_workspace_step(step, workspace.logger)
        managed = runner if runner is not None else ProcessManagedToolRunner()
        with active_managed_runner(managed), child_termination_collector() as collected_terms:
            ok = run_step(workspace=workspace, step=step, ecc_module=ecc_module) is True
        return StepReport(
            step_id=str(getattr(step, "name", "post_route_lec")),
            attempt_id=str(get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or "att_0"),
            tool_id=self.manifest.tool_id,
            status="ok" if ok else "failed",
            child_terminations=tuple(deduplicate_child_terminations(collected_terms)),
        )

    def execute(self, step: PreparedStep, runner: ManagedToolRunner) -> StepReport:
        attempt_id = str(step.metadata.get("attempt_id", "att_0"))
        # P1-N07: Empty invocation list MUST fail closed (never silently succeed!).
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
                adapter="kepler_formal",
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
            full_log = ""
            if report.stdout_log_path.is_file():
                full_log += report.stdout_log_path.read_text(encoding="utf-8", errors="replace")
            if report.stderr_log_path.is_file():
                full_log += "\n" + report.stderr_log_path.read_text(
                    encoding="utf-8", errors="replace"
                )
            cls = classify_kepler_formal_output(
                full_log,
                report.raw_returncode,
                argv=spec.argv,
                signal_number=report.signal_number,
            )
            # P1-N07: Only proven Equivalent (or explicit --dump-only Exported with non-proven gate)
            # succeeds;
            # Different / PartiallyProved / Inconclusive map to violated, never conflated with
            # proven!
            if cls.verdict in {"Equivalent", "Exported"}:
                status = "ok"
            elif cls.verdict in {"Different", "PartiallyProved", "Inconclusive"}:
                status = "violated"
                break
            else:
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
