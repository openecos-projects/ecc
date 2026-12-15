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

    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    log_file = Path(log_path)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_text = completed.stdout or ""
    if completed.stderr:
        if log_text and not log_text.endswith("\n"):
            log_text += "\n"
        log_text += completed.stderr
    log_file.write_text(log_text, encoding="utf-8")
    return completed
