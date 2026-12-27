"""Third-party Yosys ToolAdapter (ECC-side only; enforces returncode == 0 + artifact check)."""

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from chipcompiler.data.step.cleanup import discard_step_analysis_and_checklist, unlink_owned_file
from chipcompiler.data.tool.model import ToolManifest
from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.layout import YosysStep
from chipcompiler.data.workspace.models import Workspace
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
from chipcompiler.tools.yosys.artifacts import reset_netlists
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
            env = request.get("env")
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
                    # Re-inheriting the worker environment would restore keys removed by preflight.
                    inherit_env=env is None,
                    env=dict(env) if isinstance(env, Mapping) else {},
                    quarantine_dir=Path(str(request["quarantine_dir"]))
                    if request.get("quarantine_dir")
                    else None,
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

    def run_workspace_step(
        self,
        *,
        workspace: Workspace,
        step: YosysStep,
        ecc_module: Any = None,
        runner: ManagedToolRunner | None = None,
    ) -> StepReport:
        """Production SPI entrypoint executing Yosys through prepare -> execute -> ManagedToolRunner
        (P0-N05).
        """
        import os

        from chipcompiler.data.workspace.logging import log_workspace_step
        from chipcompiler.replay.log import open_step_log
        from chipcompiler.runtime.protocol.termination import get_active_attempt_id
        from chipcompiler.runtime.supervisor.managed import (
            ProcessManagedToolRunner,
            prepare_mirror_log_path,
        )
        from chipcompiler.tools.yosys import YosysSubFlow, prepare_step_scripts
        from chipcompiler.tools.yosys.runner import finish_synthesis, prepare_synthesis
        from chipcompiler.tools.yosys.utility import get_yosys_runtime, yosys_temp_env

        prepare_step_scripts(workspace, step)
        unlink_owned_file(step.subflow.path, expected_parent=step.directory)
        sub_flow = YosysSubFlow(workspace=workspace, workspace_step=step)
        log_workspace_step(step, workspace.logger)
        step_id = step.name or "synthesis"
        attempt_id = str(
            get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or f"att_{step_id}"
        )

        def invalid_step() -> StepReport:
            sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
            return StepReport(
                step_id=step_id,
                attempt_id=attempt_id,
                tool_id=self.manifest.tool_id,
                status="failed",
            )

        yosys_cmd, runtime_env = get_yosys_runtime()
        script_dir = step.script.dir or step.directory
        step_log_path = step.log.file
        if not yosys_cmd or not script_dir or not step_log_path:
            return invalid_step()
        # A rerun reuses the workspace. Never seal statistics or run facts from a prior attempt.
        discard_step_analysis_and_checklist(step)
        unlink_owned_file(step.feature.step, expected_parent=step.feature.dir)
        unlink_owned_file(step.feature.stat, expected_parent=step.feature.dir)
        prepare_mirror_log_path(step_log_path)
        with open_step_log(step_log_path) as log_file, yosys_temp_env(runtime_env) as yosys_env:
            if not prepare_synthesis(step, yosys_cmd, str(script_dir), yosys_env, log_file):
                return invalid_step()
            expected_outputs = reset_netlists(step)
            prepared = self.prepare(
                {
                    "staging_dir": str(script_dir),
                    "attempt_id": attempt_id,
                    "step_id": step_id,
                    "invocation_id": "yosys_main",
                    "argv": [*yosys_cmd, "yosys_synthesis.tcl"],
                    "env": yosys_env,
                    "expected_outputs": expected_outputs,
                },
                {"upstream_generation_ids": {}},
            )
            if runner is None:
                runner = ProcessManagedToolRunner()
            if (
                isinstance(runner, ProcessManagedToolRunner)
                and runner.mirror_log_path in (None, step_log_path)
                and runner.mirror_stream is None
                and runner.stdout_fd is None
                and runner.reply is None
            ):
                runner = replace(
                    runner, merge_stderr=True, mirror_log_path=None, mirror_stream=log_file.buffer
                )
            report = self.execute(prepared, runner)
        if report.status != "ok":
            sub_flow.update_step(step_name="run yosys", state=StateEnum.Invalid)
            return report
        if not finish_synthesis(workspace, step, sub_flow, ecc_module):
            return replace(report, status="failed")
        return report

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
                # Production yosys_synthesis.tcl writes `<target>.gz.tmp` before run_workspace_step
                # atomically stream-compresses it to `<target>.gz` via `_finalize_gzip_netlist`.
                has_final = out_file.is_file() and out_file.stat().st_size > 0
                staged = Path(f"{out_file}.tmp") if out_file.suffix == ".gz" else None
                has_staged = staged is not None and staged.is_file() and staged.stat().st_size > 0
                if not (has_final or has_staged):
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
