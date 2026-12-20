"""Outcomes for tests replacing the managed runner at its invocation boundary."""

from chipcompiler.runtime.protocol.invocation import InvocationReport, InvocationSpec


def completed(spec: InvocationSpec, code: int = 0) -> InvocationReport:
    logs = spec.log_dir or spec.cwd / "logs" / spec.invocation_id
    return InvocationReport(
        invocation_id=spec.invocation_id,
        attempt_id=spec.attempt_id,
        step_id=spec.step_id,
        tool_id=spec.tool_id,
        tool_version=spec.tool_version,
        raw_returncode=code,
        signal_number=-code if code < 0 else None,
        signal_name=None,
        timed_out=False,
        duration_sec=0.0,
        stdout_log_path=logs / "stdout.log",
        stderr_log_path=logs / "stderr.log",
        termination_record_path=logs / "termination.json",
        termination_record={},
        tool_result=None,
        tool_result_status="not_expected",
        raw_crash_fact=None,
        repro_manifest_path=None,
    )
