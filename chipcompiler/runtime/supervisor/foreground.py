"""Foreground GUI applications share the caller's terminal and signal group."""

import subprocess


def run_viewer(argv: list[str]) -> int:
    """Wait for an interactive viewer, leaving its session and standard streams attached."""
    return subprocess.run(argv, check=False).returncode
