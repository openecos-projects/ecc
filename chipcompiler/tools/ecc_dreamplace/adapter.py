"""First-party ecc-dreamplace ToolAdapter."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.engine.step.managed import InvocationSpec
from chipcompiler.tools.ecc_dreamplace.extractor import DreamPlaceDiagnosticExtractor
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


class DreamPlaceToolAdapter:
    def __init__(self, manifest: ToolManifest) -> None:
        self.manifest = manifest
        self._extractor = DreamPlaceDiagnosticExtractor()

    def probe(self, runtime: ProbeContext) -> ProbeReport:
        _ = runtime
        from chipcompiler.tools.ecc_dreamplace import is_eda_exist

        return ProbeReport(bool(is_eda_exist()), self.manifest.tool_id, tool_version="0.1.0-alpha")

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep:
        staging_dir = Path(str(request["staging_dir"]))
        attempt_id = str(request["attempt_id"])
        step_id = str(request.get("step_id", "placement"))
        argv = tuple(str(x) for x in request.get("argv", ()))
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
                    quarantine_dir=Path(str(request["quarantine_dir"])) if request.get("quarantine_dir") else None,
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
                adapter="ecc_dreamplace",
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
