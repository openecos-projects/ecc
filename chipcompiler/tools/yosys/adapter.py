"""Third-party Yosys ToolAdapter (ECC-side only; enforces returncode == 0 + artifact check)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.engine.step.managed import InvocationSpec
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
from chipcompiler.tools.yosys.extractor import YosysDiagnosticExtractor


class YosysToolAdapter:
    def __init__(self, manifest: ToolManifest) -> None:
        self.manifest = manifest
        self._extractor = YosysDiagnosticExtractor()

    def probe(self, runtime: ProbeContext) -> ProbeReport:
        _ = runtime
        from chipcompiler.tools.yosys import is_eda_exist

        return ProbeReport(bool(is_eda_exist()), self.manifest.tool_id)

    def prepare(self, request: Mapping[str, Any], inputs: Mapping[str, Any]) -> PreparedStep:
        staging_dir = Path(str(request["staging_dir"]))
        attempt_id = str(request["attempt_id"])
        argv = tuple(str(x) for x in request.get("argv", ()))
        specs: tuple[InvocationSpec, ...] = ()
        if argv:
            specs = (
                InvocationSpec(
                    argv=argv,
                    cwd=staging_dir,
                    step_id=str(request.get("step_id", "synthesis")),
                    step_kind="synthesis",
                    capability="synthesis.rtl@1",
                    tool_id=self.manifest.tool_id,
                    tool_version=str(request.get("tool_version", "unknown")),
                    attempt_id=attempt_id,
                    invocation_id=str(request.get("invocation_id", "inv_01")),
                    quarantine_dir=Path(str(request["quarantine_dir"])) if request.get("quarantine_dir") else None,
                    upstream_generation_ids=dict(inputs.get("upstream_generation_ids", {})),
                ),
            )
        return PreparedStep(
            step_id=str(request.get("step_id", "synthesis")),
            step_kind="synthesis",
            capability="synthesis.rtl@1",
            tool_id=self.manifest.tool_id,
            staging_dir=staging_dir,
            invocation_specs=specs,
            metadata={
                "attempt_id": attempt_id,
                "expected_outputs": tuple(request.get("expected_outputs", ())),
            },
        )

    def run_workspace_step(self, *, workspace: Any, step: Any, ecc_module: Any = None) -> StepReport:
        """Production SPI entrypoint executing a Yosys workspace step via this adapter (P0-N05)."""
        from chipcompiler.tools.eda import log_workspace_step
        from chipcompiler.tools.yosys import build_step_config, run_step

        build_step_config(workspace, step)
        log_workspace_step(step, workspace.logger)
        ok = run_step(workspace=workspace, step=step, ecc_module=ecc_module) is True
        return StepReport(
            step_id=str(getattr(step, "name", "synthesis")),
            attempt_id=str(getattr(step, "attempt_id", "att_0")),
            tool_id=self.manifest.tool_id,
            status="ok" if ok else "failed",
        )

    def execute(self, step: PreparedStep, runner: ManagedToolRunner) -> StepReport:
        attempt_id = str(step.metadata.get("attempt_id", "att_0"))
        expected_outputs = tuple(Path(p) for p in step.metadata.get("expected_outputs", ()))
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
                adapter="yosys",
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

        if status == "ok" and expected_outputs:
            for out_file in expected_outputs:
                if not out_file.is_file() or out_file.stat().st_size == 0:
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
