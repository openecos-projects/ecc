"""Evidence that a workspace directory was intentionally left unregistered."""

import json
from pathlib import Path

_KEY = "unregistered_workspaces"


def record_workspace_unregistration(
    manifest: dict, workspace: Path, command_id: str, fingerprint: str
) -> None:
    records = manifest.get(_KEY)
    if not isinstance(records, dict):
        records = manifest[_KEY] = {}
    records[str(workspace)] = {"command_id": command_id, "fingerprint": fingerprint}


def clear_workspace_unregistration(manifest: dict, workspace: Path) -> None:
    records = manifest.get(_KEY)
    if isinstance(records, dict) and records.pop(str(workspace), None) is not None and not records:
        manifest.pop(_KEY)


def is_intentionally_unregistered(manifest: dict, workspace: Path) -> bool:
    records = manifest.get(_KEY)
    saved = records.get(str(workspace)) if isinstance(records, dict) else None
    if not isinstance(saved, dict):
        return False
    command_id = saved.get("command_id")
    fingerprint = saved.get("fingerprint")
    if not isinstance(command_id, str) or not isinstance(fingerprint, str):
        return False
    try:
        with (workspace / "home" / "workspace-commands.json").open(encoding="utf-8") as stream:
            ledger = json.load(stream)
    except (OSError, ValueError):
        # Missing evidence cannot authorize undoing an explicit deletion.
        return True
    if not isinstance(ledger, dict) or ledger.get("schemaVersion") != 1:
        return True
    commands = ledger.get("commands")
    if not isinstance(commands, dict):
        return True
    record = commands.get(command_id)
    return isinstance(record, dict) and record.get("fingerprint") == fingerprint
