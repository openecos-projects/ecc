"""Attempt-scoped completion and termination evidence for spawned STA and iPW jobs."""

import os
import signal
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import Path
from uuid import uuid4

from chipcompiler.data.step.failure_types import FailureKind
from chipcompiler.diagnostics.core.model import StepDiagnosticError, StructuredStepError
from chipcompiler.engine.step.arbitration import FATAL_NATIVE_SIGNAL_CODES
from chipcompiler.engine.step.result_validation import (
    _validate_tool_result_file,
    _write_json_atomic,
)
from chipcompiler.tools.protocol import get_active_attempt_id, record_child_termination

from .native_guard import crash_pipe_fd


@dataclass(frozen=True)
class Corner:
    analysis: str
    name: str
    rc_corner: str = ""
    temperature: str = ""


@dataclass(frozen=True)
class Invocation:
    attempt_id: str
    invocation_id: str
    corner: Corner
    log: str
    result: Path


def _execute(
    target: Callable, args: tuple, invocation: Invocation, pipe: Connection | None
) -> None:
    # Spawn doesn't inherit the supervisor's numeric descriptor. Rebind the
    # duplicated write end before the worker initializes its native module.
    if pipe is not None:
        os.environ["ECOS_CRASH_PIPE_FD"] = str(pipe.fileno())
    os.environ["ECOS_ATTEMPT_ID"] = invocation.attempt_id
    os.environ["ECOS_INVOCATION_ID"] = invocation.invocation_id
    os.environ["ECOS_PASS_ID"] = invocation.corner.analysis
    target(*args)
    # Only normal return after native teardown publishes completion. sys.exit(0)
    # and _exit(0) cannot produce a valid tool result.
    _write_json_atomic(
        invocation.result,
        {
            "schema_version": 1,
            "attempt_id": invocation.attempt_id,
            "invocation_id": invocation.invocation_id,
            "tool_id": "ecc",
            "pass_id": invocation.corner.analysis,
            "status": "ok",
            "observations": [],
            "artifacts": [],
        },
    )


def start_corner(context, target, args: tuple, index: int, root: Path):
    if not args:
        raise ValueError("A corner job requires a log path")
    log_path = args[-1]
    job = args[-2] if len(args) > 1 else None
    corner = job.get("supervision") if isinstance(job, dict) else None
    if not isinstance(corner, Corner):
        corner = Corner("sta", str(job.get("corner", index) if isinstance(job, dict) else index))
    invocation_id = f"{corner.analysis}_corner_{index}"
    invocation = Invocation(
        get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or uuid4().hex,
        invocation_id,
        corner,
        str(log_path),
        root / invocation_id / "tool-result.v1.json",
    )
    fd = crash_pipe_fd()
    # Connection transfers the descriptor during spawn without starting a
    # resource-sharer socket. The supervisor retains ownership of the original.
    pipe = Connection(os.dup(fd), readable=False) if fd is not None else None
    try:
        process = context.Process(target=_execute, args=(target, args, invocation, pipe))
        process.start()
    finally:
        if pipe is not None:
            pipe.close()
    return process, invocation


def finish_corner(process, invocation: Invocation, *, cancelled: bool = False) -> None:
    """Capture wait status while the child handle is still valid, including during cleanup."""
    rc = process.exitcode
    sig = -rc if rc < 0 else None
    cleanup = cancelled and sig in (signal.SIGTERM, signal.SIGKILL)
    corner = invocation.corner
    facts: dict[str, object] = {
        "attempt_id": invocation.attempt_id,
        "invocation_id": invocation.invocation_id,
        "tool_id": "ecc",
        "corner": corner.name,
        "rc_corner": corner.rc_corner,
        "temperature": corner.temperature,
        "raw_returncode": rc,
        "signal_number": sig,
        "log_path": invocation.log,
        "sibling_cancelled": cleanup,
    }
    status = None
    if rc == 0:
        _, status = _validate_tool_result_file(
            invocation.result,
            expected_attempt_id=invocation.attempt_id,
            expected_invocation_id=invocation.invocation_id,
            expected_pass_id=corner.analysis,
            expected_tool_id="ecc",
        )
        facts["tool_result_status"] = status
    if sig is None and status != "ok":
        facts.update(domain_failure_code="sta.corner_failed", domain_failure_confidence="confirmed")
    try:
        record_child_termination(facts)
    finally:
        process.close()
    if cleanup or status == "ok":
        return
    code = FATAL_NATIVE_SIGNAL_CODES.get(sig, "step.killed") if sig else "sta.corner_failed"
    detail = f"exited with {rc}" if rc else f"returned {status} completion evidence"
    raise StepDiagnosticError(
        StructuredStepError(
            code=code,
            kind=FailureKind.TOOL_CRASH if sig else FailureKind.TOOL_ERROR,
            message=f"{corner.analysis} corner {corner.name} {detail}, log: {invocation.log}",
            confidence="unknown" if code == "step.killed" else "confirmed",
            substage=invocation.invocation_id,
            facts=facts,
        )
    )


def cancel_corners(active: list[tuple]) -> None:
    """Reap siblings without replacing the exception that stopped the batch."""
    stopped = set()
    for process, invocation in active:
        if process.is_alive():
            process.terminate()
            stopped.add(invocation)
    for process, invocation in active:
        process.join(timeout=5)
        if process.is_alive():
            process.kill()
            process.join()
        # An independently failed sibling still has a recorded termination.
        with suppress(StepDiagnosticError):
            finish_corner(process, invocation, cancelled=invocation in stopped)
