"""Batch KLayout CLI resolution and invocation helpers."""

import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path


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
) -> subprocess.CompletedProcess[str]:
    """Run ``klayout -b -r <script>`` with ``-rd key=value`` arguments and capture logs."""
    klayout_bin = resolve_klayout_bin()
    script_path = Path(script)
    if not script_path.is_file():
        raise FileNotFoundError(f"KLayout batch script not found: {script_path}")

    cmd: list[str] = [str(klayout_bin), "-b", "-r", str(script_path)]
    for key, value in rd_vars.items():
        cmd.extend(["-rd", f"{key}={value}"])

    from chipcompiler.engine.step.managed import InvocationSpec
    from chipcompiler.tools.protocol import (
        get_active_attempt_id,
        get_active_managed_runner,
        record_child_termination,
    )

    log_file = Path(log_path)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    active_runner = get_active_managed_runner()
    if active_runner is not None:
        attempt_id = str(
            get_active_attempt_id() or os.environ.get("ECOS_ATTEMPT_ID") or "att_klayout"
        )
        spec = InvocationSpec(
            argv=tuple(cmd),
            cwd=log_file.parent,
            step_id="klayout",
            step_kind="visualization",
            capability="layout.render@1",
            tool_id="klayout",
            tool_version="unknown",
            attempt_id=attempt_id,
            invocation_id="klayout_batch",
            timeout_sec=float(timeout_s),
            log_dir=log_file.parent,
        )
        inv_report = active_runner.invoke(spec)
        stdout_text = (
            inv_report.stdout_log_path.read_text(encoding="utf-8", errors="replace")
            if inv_report.stdout_log_path.is_file()
            else ""
        )
        stderr_text = (
            inv_report.stderr_log_path.read_text(encoding="utf-8", errors="replace")
            if inv_report.stderr_log_path.is_file()
            else ""
        )
        raw_rc = (
            inv_report.raw_returncode
            if inv_report.raw_returncode is not None
            else (-inv_report.signal_number if inv_report.signal_number is not None else 1)
        )
        completed = subprocess.CompletedProcess(cmd, raw_rc, stdout_text, stderr_text)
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
        log_text = completed.stdout or ""
        if completed.stderr:
            if log_text and not log_text.endswith("\n"):
                log_text += "\n"
            log_text += completed.stderr
        log_file.write_text(log_text, encoding="utf-8")
        # R6-03: An already-established timeout MUST fail closed even if KLayout caught SIGTERM and
        # exited 0!
        if inv_report.timed_out or term_rec.get("effective_stop_event_id"):
            raise subprocess.TimeoutExpired(cmd, timeout_s, output=stdout_text, stderr=stderr_text)
        return completed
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
    log_text = completed.stdout or ""
    if completed.stderr:
        if log_text and not log_text.endswith("\n"):
            log_text += "\n"
        log_text += completed.stderr
    log_file.write_text(log_text, encoding="utf-8")
    return completed
