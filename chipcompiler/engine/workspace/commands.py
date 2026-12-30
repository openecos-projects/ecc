"""Workspace command identity, retries and persisted receipts."""

import hashlib
import json
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any

from chipcompiler.data.workspace.errors import WorkspaceLifecycleError


def request_revision(expected_revision: int, *, pinned: bool) -> int | None:
    """The revision that belongs to the identity of a command.

    A caller that names the revision it expects makes it part of the request.
    A caller that names none is given the current revision for the check only:
    that number changes when the command succeeds, so it must not tell a retry
    of the same command apart from its first execution.
    """
    return expected_revision if pinned else None


def workspace_command_fingerprint(
    kind: str,
    spec: object,
    bindings: object,
    expected_revision: int | None = None,
) -> str:
    payload = json.dumps(
        {
            "kind": kind,
            "spec": spec,
            "bindings": bindings,
            "expectedWorkspaceRevision": expected_revision,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def read_workspace_commands(path: Path) -> dict[str, Any]:
    command_path = path / "home" / "workspace-commands.json"
    try:
        payload = json.loads(command_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schemaVersion": 1, "commands": {}}
    if (
        not isinstance(payload, dict)
        or payload.get("schemaVersion") != 1
        or not isinstance(payload.get("commands"), dict)
    ):
        raise WorkspaceLifecycleError("workspace_invalid", "Invalid Workspace command ledger")
    return payload


def command_retry_record(path: Path, command_id: str, fingerprint: str) -> dict | None:
    record = read_workspace_commands(path)["commands"].get(command_id)
    if record is None:
        return None
    if not isinstance(record, dict) or record.get("fingerprint") != fingerprint:
        raise WorkspaceLifecycleError(
            "idempotency_conflict", f"command id reused with different input: {command_id}"
        )
    return record


def command_retry_matches(path: Path, command_id: str, fingerprint: str) -> bool:
    return command_retry_record(path, command_id, fingerprint) is not None


def write_workspace_command(
    path: Path,
    command_id: str,
    fingerprint: str,
    workspace_id: str,
    workspace_revision: int,
    metadata: dict[str, Any] | None = None,
) -> None:
    if not command_id:
        return
    payload = read_workspace_commands(path)
    record = {
        "fingerprint": fingerprint,
        "result": {
            "workspaceId": workspace_id,
            "workspaceRevision": workspace_revision,
        },
    }
    if metadata is not None:
        record["metadata"] = deepcopy(metadata)
    payload["commands"][command_id] = record
    save_workspace_commands(path, payload)


def save_workspace_commands(path: Path, payload: dict[str, Any]) -> None:
    from chipcompiler.utility.json import json_write

    if not json_write(path / "home" / "workspace-commands.json", payload):
        raise OSError("Failed to persist Workspace command ledger")


def _copy_workspace_commands(source: Path, destination: Path) -> None:
    source_path = source / "home" / "workspace-commands.json"
    if source_path.is_file():
        shutil.copy2(source_path, destination / "home" / "workspace-commands.json")
