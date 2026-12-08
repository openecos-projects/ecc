"""Atomically replace session receipts under a stable, project-local directory lock."""

import fcntl
import os
import re
from contextlib import contextmanager
from pathlib import Path

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import OutputBudgeter, PathGuard, json_text, read_object
from ecc_agent.tools.local_files import write_atomic


class Store:
    def __init__(self, project: Path):
        self.guard = PathGuard(project)
        self.directory = self.guard.resolve_unlinked(".ecc_agent_tuning")

    def path(self, session_id: str) -> Path:
        if not re.fullmatch("[0-9a-f]{12}", session_id):
            raise ToolError("Invalid tuning session ID")
        return self.guard.resolve_unlinked(self.directory / (session_id + ".json"))

    @contextmanager
    def locked(self, *, create: bool = False):
        if create:
            self.directory.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.guard.resolve_unlinked(self.directory), os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if create:
                os.fchmod(fd, 0o700)
            yield
        finally:
            os.close(fd)

    def load(self, session_id: str) -> Arguments:
        state = read_object(self.path(session_id))
        if state.get("sessionId") != session_id:
            raise ToolError("Tuning receipt belongs to another session")
        for number, row in enumerate(state["rounds"], 1):
            for index, candidate in enumerate(row["candidates"], 1):
                if candidate["workspaceId"] != f"cand_l2_{session_id}_r{number}_{index}":
                    raise ToolError("Unexpected workspace in tuning receipt")
        return state

    def save(self, state: Arguments) -> None:
        write_atomic(self.guard, self.path(state["sessionId"]), json_text(state), mode=0o600)

    def list_sessions(self, workspace: str | None) -> Arguments:
        summaries = []
        for path in self.directory.glob("*.json"):
            state = self.load(path.stem)
            if workspace is None or state["workspaceId"] == workspace:
                item = {
                    key: state[key]
                    for key in ("sessionId", "workspaceId", "label", "status", "stopReason")
                }
                summaries.append((state["_started"], item))
        result: Arguments = {
            "sessions": [],
            "total": len(summaries),
            "adoptRequiresConfirmation": True,
        }
        for _, item in sorted(summaries, key=lambda row: row[0], reverse=True):
            result["sessions"].append(item)
            if not OutputBudgeter().fits_wire_budget(json_text(result)):
                result["sessions"].pop()
                break
        return result
