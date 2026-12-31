"""Attempt-scoped completion and termination evidence for native corner jobs."""

import os
import signal
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import NoReturn
from uuid import uuid4

from chipcompiler.data.step.failure_types import FailureKind
from chipcompiler.diagnostics.core.model import StepDiagnosticError, StructuredStepError
from chipcompiler.runtime.protocol.termination import (
    FATAL_NATIVE_SIGNAL_CODES,
    get_active_attempt_id,
    record_child_termination,
)
from chipcompiler.runtime.supervisor.validation import (
    _validate_tool_result_file,
    _write_json_atomic,
)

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


def make_invocation(corner: Corner, index: int, log_path: str | Path, root: Path) -> Invocation:
    invocation_id = f"{corner.analysis}_corner_{index}"
    return Invocation(
        get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or uuid4().hex,
        invocation_id,
        corner,
        str(log_path),
        root / invocation_id / "tool-result.v1.json",
    )


def open_crash_pipe() -> Connection | None:
    # Spawn transfers the duplicate, not the supervisor's numeric descriptor.
    fd = crash_pipe_fd()
    return Connection(os.dup(fd), readable=False) if fd is not None else None


def bind_invocation_env(invocation: Invocation) -> None:
    os.environ["ECOS_ATTEMPT_ID"] = invocation.attempt_id
    os.environ["ECOS_INVOCATION_ID"] = invocation.invocation_id
    os.environ["ECOS_PASS_ID"] = invocation.corner.analysis


def publish_completion(invocation: Invocation) -> None:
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


def validate_completion(invocation: Invocation) -> str:
    _, status = _validate_tool_result_file(
        invocation.result,
        expected_attempt_id=invocation.attempt_id,
        expected_invocation_id=invocation.invocation_id,
        expected_pass_id=invocation.corner.analysis,
        expected_tool_id="ecc",
    )
    return status


def _build_facts(
    invocation: Invocation, *, rc: int, sig: int | None, cleanup: bool, status: str | None
) -> dict[str, object]:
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
    if status is not None:
        facts["tool_result_status"] = status
    if sig is None and status != "ok":
        facts.update(domain_failure_code="sta.corner_failed", domain_failure_confidence="confirmed")
    return facts


def _diagnostic_error(
    invocation: Invocation,
    facts: dict[str, object],
    *,
    rc: int,
    sig: int | None,
    status: str | None,
) -> StepDiagnosticError:
    corner = invocation.corner
    code = FATAL_NATIVE_SIGNAL_CODES.get(sig, "step.killed") if sig else "sta.corner_failed"
    detail = f"exited with {rc}" if rc else f"returned {status} completion evidence"
    return StepDiagnosticError(
        StructuredStepError(
            code=code,
            kind=FailureKind.TOOL_CRASH if sig else FailureKind.TOOL_ERROR,
            message=f"{corner.analysis} corner {corner.name} {detail}, log: {invocation.log}",
            confidence="unknown" if code == "step.killed" else "confirmed",
            substage=invocation.invocation_id,
            facts=facts,
        )
    )


def complete_reused_corner(invocation: Invocation) -> None:
    """Commit a validated result only once ownership of the next job has transferred."""
    record_child_termination(_build_facts(invocation, rc=0, sig=None, cleanup=False, status="ok"))


def _record_and_close(process, facts: dict[str, object]) -> None:
    try:
        record_child_termination(facts)
    finally:
        process.close()


def fail_invalid_completion(process, invocation: Invocation, status: str) -> NoReturn:
    # The signal used to reap a worker waiting for its next request isn't the fault.
    facts = _build_facts(invocation, rc=0, sig=None, cleanup=False, status=status)
    _record_and_close(process, facts)
    raise _diagnostic_error(invocation, facts, rc=0, sig=None, status=status)


def finish_corner(
    process, invocation: Invocation, *, cancelled: bool = False, completed: bool = True
) -> None:
    rc = process.exitcode
    sig = -rc if rc < 0 else None
    cleanup = cancelled and sig in (signal.SIGTERM, signal.SIGKILL)
    status = None
    if rc == 0:
        status = validate_completion(invocation) if completed else "missing"
    facts = _build_facts(invocation, rc=rc, sig=sig, cleanup=cleanup, status=status)
    _record_and_close(process, facts)
    if not cleanup and status != "ok":
        raise _diagnostic_error(invocation, facts, rc=rc, sig=sig, status=status)


def cancel_corners(active: Sequence[tuple[BaseProcess, Invocation, Callable[[], bool]]]) -> None:
    """Reap siblings without replacing the exception that stopped the batch."""
    stopped = set()
    for process, invocation, _ in active:
        if process.is_alive():
            process.terminate()
            stopped.add(invocation)
    for process, invocation, is_completed in active:
        process.join(timeout=5)
        if process.is_alive():
            process.kill()
            process.join()
        # An independently failed sibling still has a recorded termination.
        with suppress(StepDiagnosticError):
            finish_corner(
                process, invocation, cancelled=invocation in stopped, completed=is_completed()
            )
