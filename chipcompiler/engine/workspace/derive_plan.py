"""Read the committed fork plan for command retries and CLI output."""

from chipcompiler.data.workspace.derive import (
    DerivePlan,
    DeriveSummary,
    plan_derive,
    use_bounded_derive,
)
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.provenance import read_upstream_provenance
from chipcompiler.engine.workspace.commands import read_workspace_commands

__all__ = [
    "DerivePlan",
    "DeriveSummary",
    "plan_derive",
    "read_derive_summary",
    "use_bounded_derive",
]


def read_derive_summary(workspace: Workspace, command_id: str = "") -> DeriveSummary:
    """Read the committed result, never the possibly changed source workspace."""
    if command_id:
        record = read_workspace_commands(workspace.directory)["commands"].get(command_id, {})
        summary = record.get("metadata", {}).get("summary")
        if summary is not None:
            return summary

    # Engine callers without a command ID and forks predating summary metadata.
    names = [r["name"] for r in workspace.flow.steps()]
    provenance = read_upstream_provenance(workspace.directory) or {}
    mode = provenance.get("mode", "full_reset")
    start = names.index(provenance["entry_step"]) if mode == "continuation" else 0
    return {"mode": mode, "preserved_steps": names[:start], "reset_steps": names[start:]}
