"""Shared Yosys invocation identity and short-lived frontend probes."""

import subprocess
import tempfile
from pathlib import Path

from chipcompiler.runtime.protocol.invocation import InvocationSpec
from chipcompiler.runtime.protocol.termination import (
    get_active_attempt_id,
    get_active_upstream_generations,
)
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.runtime.supervisor.observation import new_attempt_id


def yosys_invocation(
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    invocation_id: str,
    *,
    timeout: int | None = None,
    log_dir: Path | None = None,
) -> InvocationSpec:
    return InvocationSpec(
        argv=tuple(command),
        cwd=cwd,
        env=env,
        inherit_env=False,
        step_id="synthesis",
        step_kind="synthesis",
        capability="synthesis.rtl@1",
        tool_id="yosys",
        tool_version="unknown",
        attempt_id=get_active_attempt_id() or new_attempt_id(),
        upstream_generation_ids=get_active_upstream_generations(),
        invocation_id=invocation_id,
        timeout_sec=timeout,
        log_dir=log_dir,
    )


def probe(
    command: list[str], env: dict[str, str], timeout: int, *, cwd: str | None = None
) -> subprocess.CompletedProcess[bytes]:
    # A version query must work even from a read-only current directory.
    with tempfile.TemporaryDirectory(prefix="ecc-yosys-probe-") as scratch:
        spec = yosys_invocation(
            command,
            Path(cwd) if cwd else Path.cwd(),
            env,
            "yosys_probe",
            timeout=timeout,
            log_dir=Path(scratch),
        )
        report = ProcessManagedToolRunner(merge_stderr=True, stdin_devnull=True).invoke(spec)
        output = report.stdout_log_path.read_bytes()
        if report.timed_out:
            raise subprocess.TimeoutExpired(command, timeout, output=output)
        return subprocess.CompletedProcess(
            command, report.raw_returncode if report.raw_returncode is not None else 1, output
        )
