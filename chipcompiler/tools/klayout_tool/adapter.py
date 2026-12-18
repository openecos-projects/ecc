"""Third-party KLayout ToolAdapter (ECC-side only; zero upstream edits)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.engine.step.managed import InvocationSpec
from chipcompiler.tools.klayout_tool.extractor import KLayoutDiagnosticExtractor
from chipcompiler.tools.protocol import (
    ExtractionContext,
    ManagedToolRunner,
    PreparedStep,
    ProbeContext,
    ProbeReport,
    StepReport,
    ToolManifest,
    safe_run_extractor,
)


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
                    step_kind="visualization",
                    capability="layout.render@1",
                    tool_id=self.manifest.tool_id,
                    tool_version=str(request.get("tool_version", "unknown")),
                    attempt_id=attempt_id,
                    invocation_id=str(request.get("invocation_id", "inv_01")),
                    quarantine_dir=Path(str(request["quarantine_dir"])) if request.get("quarantine_dir") else None,
                    upstream_generation_ids=dict(inputs.get("upstream_generation_ids", {})),
                ),
            )
        return PreparedStep(
            step_id=step_id,
            step_kind="visualization",
            capability="layout.render@1",
            tool_id=self.manifest.tool_id,
            staging_dir=staging_dir,
            invocation_specs=specs,
            metadata={"attempt_id": attempt_id},
        )

    def execute(self, step: PreparedStep, runner: ManagedToolRunner) -> StepReport:
        attempt_id = str(step.metadata.get("attempt_id", "att_0"))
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
