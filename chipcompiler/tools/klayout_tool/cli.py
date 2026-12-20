"""Batch KLayout CLI resolution and invocation helpers."""

import os
import shutil
import subprocess
from collections.abc import Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path

_STEP = ContextVar("klayout_step", default="gds_preview")
_CAPABILITIES = {
    "gds_preview": "layout.render",
    "chip_finish": "layout.chip_finish",
    "dummy_fill": "layout.dummy_fill",
    "gds_drc": "verification.gds_drc",
    "density_check": "verification.density",
    "gds_antenna": "verification.gds_antenna",
    "gds_lvs": "verification.gds_lvs",
}


def step_capability(step_id: str) -> str:
    return _CAPABILITIES.get(step_id, "layout.render") + "@1"


@contextmanager
def active_klayout_step(step_id: str):
    token = _STEP.set(step_id)
    try:
        yield
    finally:
        _STEP.reset(token)


def _log_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def resolve_klayout_bin_or_none() -> Path | None:
    """Return the KLayout executable from ``KLAYOUT_BIN`` or ``PATH``, or ``None``."""
    configured = os.environ.get("KLAYOUT_BIN", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        return None
    found = shutil.which("klayout")
    return Path(found) if found else None


def resolve_klayout_bin() -> Path:
    """Return the KLayout executable path or raise ``FileNotFoundError`` fail-closed."""
    configured = os.environ.get("KLAYOUT_BIN", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        raise FileNotFoundError(
            f"KLAYOUT_BIN points to a missing or non-executable file: {candidate}"
        )
    found = shutil.which("klayout")
    if found:
        return Path(found)
    raise FileNotFoundError(
        "KLayout CLI binary not found. Install klayout on PATH or set KLAYOUT_BIN "
        "to an executable klayout binary."
    )


def run_klayout_batch(
    script: Path,
    rd_vars: Mapping[str, str],
    log_path: Path,
    timeout_s: int = 3600,
    *,
    step_id: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``klayout -b -r <script>`` with ``-rd key=value`` arguments and capture logs."""
    klayout_bin = resolve_klayout_bin()
    script_path = Path(script)
    if not script_path.is_file():
        raise FileNotFoundError(f"KLayout batch script not found: {script_path}")

    cmd: list[str] = [str(klayout_bin), "-b", "-r", str(script_path)]
    for key, value in rd_vars.items():
        cmd.extend(["-rd", f"{key}={value}"])

    from chipcompiler.runtime.protocol.invocation import InvocationSpec
    from chipcompiler.runtime.protocol.termination import (
        get_active_attempt_id,
        get_active_upstream_generations,
        record_child_termination,
    )
    from chipcompiler.runtime.spi.tool import get_active_managed_runner

    log_file = Path(log_path)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    active_runner = get_active_managed_runner()
    if active_runner is not None:
        attempt_id = str(
            get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or "att_klayout"
        )
        step_id = step_id or _STEP.get()
        spec = InvocationSpec(
            argv=tuple(cmd),
            cwd=log_file.parent,
            step_id=step_id,
            step_kind=step_id,
            capability=step_capability(step_id),
            upstream_generation_ids=get_active_upstream_generations(),
            tool_id="klayout",
            tool_version="unknown",
            attempt_id=attempt_id,
            invocation_id="klayout_batch",
            timeout_sec=float(timeout_s),
            log_dir=log_file.parent,
        )
        inv_report = active_runner.invoke(spec)
        raw_rc = (
            inv_report.raw_returncode
            if inv_report.raw_returncode is not None
            else (-inv_report.signal_number if inv_report.signal_number is not None else 1)
        )
        term_rec = (
            inv_report.termination_record if isinstance(inv_report.termination_record, dict) else {}
        )
        record_child_termination(
            {
                "attempt_id": attempt_id,
                "invocation_id": "klayout_batch",
                "tool_id": "klayout",
                "raw_returncode": raw_rc,
                "signal_number": inv_report.signal_number
                if inv_report.signal_number is not None
                else (-raw_rc if raw_rc < 0 else None),
                "timed_out": inv_report.timed_out,
                "stop_events": list(term_rec.get("stop_events") or []),
                "effective_stop_event_id": term_rec.get("effective_stop_event_id"),
                "tool_result_status": inv_report.tool_result_status,
            }
        )
        events = term_rec.get("stop_events") or []
        effective = term_rec.get("effective_stop_event_id")
        reason = next(
            (
                event.get("reason")
                for event in events
                if isinstance(event, Mapping)
                and (
                    (effective and event.get("event_id") == effective)
                    or (
                        not effective
                        and event.get("dispatch_state") in {"effective", "blocked_remaining_steps"}
                    )
                )
            ),
            None,
        )
        if not effective and not reason and (raw_rc or inv_report.timed_out):
            reason = next(
                (
                    event.get("reason")
                    for event in events
                    if isinstance(event, Mapping) and event.get("dispatch_state") == "sent"
                ),
                None,
            )
        stdout = _log_text(inv_report.stdout_log_path)
        stderr = _log_text(inv_report.stderr_log_path)
        completed = subprocess.CompletedProcess(cmd, raw_rc, stdout, stderr)
        if inv_report.timed_out or effective or reason:
            from chipcompiler.diagnostics.core.model import StepDiagnosticError, StructuredStepError
            from chipcompiler.runtime.protocol.termination import STOP_REASON_CODE

            with suppress(OSError):
                _save_log(log_file, stdout, stderr)
            if reason in {"step_timeout", "startup_timeout", "wall_timeout", "job_timeout"} or (
                inv_report.timed_out and not reason
            ):
                raise subprocess.TimeoutExpired(cmd, timeout_s, output=stdout, stderr=stderr)
            raise StepDiagnosticError(
                StructuredStepError(
                    code=STOP_REASON_CODE.get(str(reason), "worker.interrupted"),
                    message=f"KLayout {step_id} stopped: {reason or effective}",
                    kind="cancelled" if reason == "user_cancel" else "interrupted",
                    substage=step_id,
                    facts={"reason": reason, "effective_stop_event_id": effective},
                )
            )
    else:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        record_child_termination(
            {
                "attempt_id": str(
                    get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or "att_klayout"
                ),
                "invocation_id": "klayout_batch",
                "tool_id": "klayout",
                "raw_returncode": completed.returncode,
                "signal_number": (-completed.returncode if completed.returncode < 0 else None),
            }
        )
    _save_log(log_file, completed.stdout, completed.stderr)
    return completed


def _save_log(path: Path, stdout: str, stderr: str) -> None:
    separator = "\n" if stdout and stderr and not stdout.endswith("\n") else ""
    path.write_text(stdout + separator + stderr, encoding="utf-8")
