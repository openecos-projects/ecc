"""Third-party Yosys ToolAdapter (ECC-side only; enforces returncode == 0 + artifact check)."""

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
                    env=dict(request.get("env", {}))
                    if isinstance(request.get("env"), Mapping)
                    else {},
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
        workspace: Any,
        step: Any,
        ecc_module: Any = None,
        runner: ManagedToolRunner | None = None,
    ) -> StepReport:
        """Production SPI entrypoint executing Yosys through prepare -> execute -> ManagedToolRunner
        (P0-N05).
        """
        import os

        import chipcompiler.tools.yosys.runner as yosys_runner
        from chipcompiler.data.workspace.logging import log_workspace_step
        from chipcompiler.runtime.protocol.termination import get_active_attempt_id
        from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
        from chipcompiler.tools.yosys import build_step_config
        from chipcompiler.tools.yosys.utility import get_yosys_runtime, yosys_temp_env

        build_step_config(workspace, step)
        log_workspace_step(step, workspace.logger)
        step_id = str(getattr(step, "name", "synthesis") or "synthesis")
        attempt_id = str(
            get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or f"att_{step_id}"
        )
        yosys_cmd, runtime_env = get_yosys_runtime()
        script_dir = getattr(getattr(step, "script", None), "dir", None) or getattr(
            step, "directory", None
        )
        if not yosys_cmd or not script_dir:
            return StepReport(
                step_id=step_id,
                attempt_id=attempt_id,
                tool_id=self.manifest.tool_id,
                status="failed",
            )
        staging_dir = Path(str(script_dir))
        output_obj = getattr(step, "output", None)
        expected_outputs = tuple(
            p
            for p in (
                getattr(output_obj, "verilog", None),
                getattr(output_obj, "sim_verilog", None),
                getattr(output_obj, "golden_verilog", None),
            )
            if p
        )
        for stale_target in expected_outputs:
            for p in (Path(stale_target), Path(f"{stale_target}.tmp")):
                if p.is_file():
                    p.unlink()
        step_log_raw = getattr(getattr(step, "log", None), "file", None)
        step_log_path = Path(str(step_log_raw)) if step_log_raw else None
        base_env = dict(runtime_env) if isinstance(runtime_env, Mapping) else {}
        with yosys_temp_env(base_env) as yosys_env:
            prepared = self.prepare(
                {
                    "staging_dir": str(staging_dir),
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
                managed: ManagedToolRunner = ProcessManagedToolRunner(
                    merge_stderr=True, mirror_log_path=step_log_path
                )
            elif (
                isinstance(runner, ProcessManagedToolRunner)
                and runner.mirror_log_path is None
                and runner.stdout_fd is None
                and runner.reply is None
                and step_log_path is not None
            ):
                managed = ProcessManagedToolRunner(
                    merge_stderr=True,
                    mirror_log_path=step_log_path,
                    stdin_devnull=runner.stdin_devnull,
                )
            else:
                managed = runner
            report = self.execute(prepared, managed)
        if report.status != "ok":
            return report
        # Post-process gzip netlists & verify structural Verilog completeness (P1-14).
        for target in expected_outputs:
            yosys_runner._finalize_gzip_netlist(target)
        for target in expected_outputs:
            target_path = Path(target)
            if not target_path.is_file() or target_path.stat().st_size == 0:
                return StepReport(
                    step_id=step_id,
                    attempt_id=attempt_id,
                    tool_id=self.manifest.tool_id,
                    status="failed",
                    invocations=report.invocations,
                    diagnostics=report.diagnostics,
                )
            err = yosys_runner._output_netlist_error(workspace, target)
            if err is not None:
                return StepReport(
                    step_id=step_id,
                    attempt_id=attempt_id,
                    tool_id=self.manifest.tool_id,
                    status="failed",
                    invocations=report.invocations,
                    diagnostics=report.diagnostics,
                )
        if ecc_module is not None and not getattr(
            getattr(workspace, "flow", None), "no_clock", False
        ):
            yosys_runner._run_ecc_synthesis_sta(workspace, step, ecc_module=ecc_module)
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
