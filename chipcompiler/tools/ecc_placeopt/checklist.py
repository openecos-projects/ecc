"""Checklist integration for ecc-placeopt steps."""

from __future__ import annotations

from chipcompiler.data.checklist import Checklist, CheckState
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.signoff_checklist import refresh_step_checklist

__all__ = ["PlaceOptChecklist"]


class PlaceOptChecklist:
    """Maintain step checklists backed by ``ecc-placeopt`` telemetry and signoff checks."""

    def __init__(self, workspace: Workspace, workspace_step: WorkspaceStep):
        self.workspace = workspace
        self.workspace_step = workspace_step
        self.build_checklist()

    def build_checklist(self) -> list:
        refresh_step_checklist(self.workspace, self.workspace_step)
        items = self.workspace_step.checklist.checklist
        return items if isinstance(items, list) else []

    def save(self) -> bool:
        checklist = Checklist(path=self.workspace_step.checklist.path or "")
        return checklist.save()

    def update_item(
        self,
        step: str,
        type: str,
        item: str,
        state: str | CheckState,
    ) -> None:
        checklist = Checklist(path=self.workspace_step.checklist.path or "")
        checklist.update(step=step, type=type, item=item, state=state)

    def check(self) -> bool:
        return refresh_step_checklist(self.workspace, self.workspace_step)
