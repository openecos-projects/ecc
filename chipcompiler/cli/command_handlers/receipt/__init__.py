"""Render the same allowlisted receipt for machine and human readers."""

import json
from pathlib import Path

from .builder import build_receipt


def _display(value: object) -> str:
    if isinstance(value, list):
        return ", ".join(map(str, value)) or "none recorded"
    return str(value) if value is not None else "unavailable"


def render_receipt(workspace: Path, format_: str) -> str:
    receipt = build_receipt(workspace)
    if format_ == "json":
        return json.dumps(receipt, indent=2, allow_nan=False)
    execution = receipt["execution"]
    scope = receipt["evidenceScope"]
    lines = [
        "# ECC Experiment Receipt",
        "",
        f"**{execution['completedSteps']}/{execution['totalSteps']} steps completed**",
        "",
        f"- `skip_steps` — {_display(execution['skip_steps'])}",
        f"- Skipped checks — {_display(scope['skippedChecks'])}",
        f"- Checklist — {scope['checklistStatus']}",
        f"- Attention items — {_display(scope['attentionItems'])}",
        f"- {scope['emir']}",
        "",
        f"> {scope['signoff']}",
    ]
    for title, section in (
        ("Design and sources", "design"),
        ("Toolchain and PDK", "toolchain"),
        ("Parameters (clock period in ns)", "parameters"),
        ("QoR, STA (ns), DRC, LVS and area (µm²)", "qor"),
    ):
        lines.extend(["", f"## {title}", "", "| Field | Value |", "| --- | --- |"])
        for key, value in receipt[section].items():
            if isinstance(value, dict):
                value = ", ".join(f"{k} = {v}" for k, v in value.items()) or None
            lines.append(f"| `{key}` | `{_display(value)}` |")
    lines.extend(
        [
            "",
            "## Reproduce",
            "",
            "Run from a copy of the project root with the recorded workspace and PDK. "
            "The Git commit identifies HEAD when this receipt was generated.",
            "",
            "```sh",
            receipt["reproduceCommand"],
            "```",
        ]
    )
    return "\n".join(lines)
