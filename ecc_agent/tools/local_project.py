"""Resolve local project and workspace selectors against the allowed root."""

from pathlib import Path
from typing import Any

from ecc_agent.mcp.registry import ToolError
from ecc_agent.policy import PathGuard, read_object


class LocalProject:
    def __init__(self, root: Path, project_id: str | None):
        self.guard = PathGuard(root)
        root_manifest = self.guard.resolve("project.json")
        if project_id is None or (
            root_manifest.is_file() and read_object(root_manifest).get("project_id") == project_id
        ):
            project_id = "."
        self.path = self.guard.resolve(project_id)
        if not self.path.is_dir():
            raise ToolError(
                "Project directory does not exist. "
                'Omit projectId (or pass ".") for the active local project.'
            )
        self.manifest_path = self.guard.resolve(self.path / "project.json")
        self.config_path = self.guard.resolve(self.path / "ecc.toml")
        self.manifest = read_object(self.manifest_path) if self.manifest_path.is_file() else {}
        self.workspaces: list[dict[str, Any]] = self.manifest.get("workspaces", [])

    def entry(self, workspace_id: str) -> dict[str, Any]:
        PathGuard.workspace_id(workspace_id)
        for entry in self.workspaces:
            if entry["workspace_id"] == workspace_id:
                return entry
        raise ToolError(f"Unknown workspace: {workspace_id}")

    def workspace(self, workspace_id: str) -> Path:
        entry = self.entry(workspace_id)
        path = self.guard.resolve(self.path / entry["workspace_path"])
        if self.path.is_relative_to(path):
            raise ToolError("Workspace resolves to a protected project path")
        return path

    def cli_args(self, workspace_id: str | None = None) -> list[str]:
        args = ["--project", str(self.path)]
        if workspace_id is not None:
            self.workspace(workspace_id)
            args.extend(("--workspace", workspace_id))
        return args
