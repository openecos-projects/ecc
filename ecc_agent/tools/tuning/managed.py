"""Let a configured one-shot managed planner select from safe proposals by index."""

import json
import os
import shutil
import subprocess

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import json_text


def managed_planner() -> str | None:
    command = os.environ.get("ECC_TUNE_PLANNER_BIN")
    return shutil.which(command) if command else None


def select(state: Arguments, options: list[dict], limit: int) -> list[dict]:
    command = managed_planner()
    if state["plannerMode"] == "managed_llm" and not command:
        raise ToolError("Configure ECC_TUNE_PLANNER_BIN or use managed_llm in ECC Cloud")
    if state["plannerMode"] not in {"managed_llm", "auto"} or not command or not state["rounds"]:
        return options[:limit]
    request = {
        key: state[key]
        for key in ("objective", "targets", "baselineMetrics", "bestMetrics", "effectiveParams")
    }
    request.update(options=options, count=min(limit, len(options)))
    try:
        result = subprocess.run(
            [command],
            input=json_text(request),
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        indices = json.loads(result.stdout)
        if (
            isinstance(indices, list)
            and len(indices) == request["count"]
            and all(type(i) is int and 0 <= i < len(options) for i in indices)
            and len(set(indices)) == len(indices)
        ):
            return [options[i] for i in indices]
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    if state["plannerMode"] == "auto":
        return options[:limit]
    raise ToolError("Managed planner did not select valid proposal indices")
