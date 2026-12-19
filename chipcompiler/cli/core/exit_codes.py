"""Stable coarse-grained CLI exit codes (ADR-D3, Alpha Direct Cut)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

EXIT_SUCCESS = 0
EXIT_ERROR = 1
EXIT_USAGE_ERROR = 2
# Read-only quality-gate commands keep their structured report on stdout while
# using dedicated non-zero codes for automation.
EXIT_GATE_FAILED = 6
EXIT_GATE_UNKNOWN = 7
# Pre-attempt operational exit codes (emitted before creating an Attempt).
EXIT_WORKSPACE_BUSY = 20
EXIT_REVISION_CONFLICT = 21
EXIT_PROCESS_NOT_RUNNING = 22
EXIT_CONTRACT_INCOMPATIBLE = 23
# Execution terminal exit codes (projected strictly from ADR-D5 arbitration).
EXIT_TOOL_CRASH = 24
EXIT_OOM_KILLED = 25
EXIT_TIMEOUT = 124

_FATAL_CRASH_CODES = frozenset(
    {
        "tool.segfault",
        "tool.abort",
        "tool.bus_error",
        "tool.floating_point_exception",
        "tool.illegal_instruction",
    }
)


def exit_code_for_arbitration(resolution: Mapping[str, Any] | Any) -> int:
    """Project an ADR-D5 ArbitrationResolution to the canonical ECC CLI exit code."""
    if isinstance(resolution, Mapping):
        job_status = str(resolution.get("job_status") or "")
        primary_code = resolution.get("primary_code")
        confidence = str(resolution.get("confidence") or "")
    else:
        job_status = str(getattr(resolution, "job_status", ""))
        primary_code = getattr(resolution, "primary_code", None)
        confidence = str(getattr(resolution, "confidence", ""))

    if job_status == "succeeded":
        return EXIT_SUCCESS
    if (
        job_status == "oom_killed"
        and primary_code == "resource.oom_killed"
        and confidence == "confirmed"
    ):
        return EXIT_OOM_KILLED
    if primary_code in _FATAL_CRASH_CODES and confidence == "confirmed":
        return EXIT_TOOL_CRASH
    if job_status == "timeout":
        return EXIT_TIMEOUT
    return EXIT_ERROR


def resolve_flow_failure_exit_code(
    flow_data: Mapping[str, Any] | None,
    failed_step: str | None,
) -> int:
    """Project authoritative ECC CLI exit code from D5 arbitration / failure facts (P0-N05)."""
    step_records = (flow_data or {}).get("steps", [])
    failed_entry = next(
        (s for s in step_records if isinstance(s, Mapping) and s.get("name") == failed_step),
        None,
    )
    failure_info = failed_entry.get("failure") if isinstance(failed_entry, Mapping) else None
    obs_info = (
        failed_entry.get("resource_observation") if isinstance(failed_entry, Mapping) else None
    )
    if isinstance(obs_info, Mapping) and isinstance(obs_info.get("arbitration"), Mapping):
        return exit_code_for_arbitration(obs_info["arbitration"])
    if isinstance(failure_info, Mapping):
        f_code = str(failure_info.get("code") or "")
        f_kind = str(failure_info.get("kind") or "")
        if f_code == "resource.oom_killed":
            return EXIT_OOM_KILLED
        if f_code in {"resource.step_timeout", "runtime.timeout"}:
            return EXIT_TIMEOUT
        if f_kind == "tool_crash" or f_code in _FATAL_CRASH_CODES:
            return EXIT_TOOL_CRASH
    return EXIT_ERROR
