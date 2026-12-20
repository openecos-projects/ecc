"""Workspace lifecycle failures shared by planning and mutation."""

from typing import Any


class WorkspaceLifecycleError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}
