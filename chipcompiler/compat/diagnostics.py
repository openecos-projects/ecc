"""Bind default operations for direct callers of the original diagnostic API."""

from collections.abc import Sequence
from pathlib import Path

from chipcompiler.cli.command_handlers import project_doctor, workspace_fork
from chipcompiler.cli.command_handlers.diagnostics import (
    inspection,
    preview_request,
    repair_operations,
)
from chipcompiler.cli.command_handlers.param_edit import workspace_context
from chipcompiler.cli.command_handlers.project_config import project_reconcile
from chipcompiler.cli.command_handlers.workspace import refresh_workspace
from chipcompiler.cli.core.inputs import (
    ProjectDoctorInput,
    ProjectReconcileInput,
    WorkspaceCheckInput,
    WorkspaceCreateInput,
    WorkspaceForkInput,
    WorkspaceRefreshInput,
)
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.project import effective_config
from chipcompiler.cli.project import run_preflight as run
from chipcompiler.cli.project.config import validate_project_config
from chipcompiler.cli.project.effective_config import validate_effective
from chipcompiler.data.flow.plan import PlannedStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.diagnostics.core.findings import Checks
from chipcompiler.diagnostics.workflows import aggregate as reports
from chipcompiler.diagnostics.workflows import preflight
from chipcompiler.diagnostics.workflows import preview as plans
from chipcompiler.diagnostics.workflows import repair as repairs
from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
from chipcompiler.engine.workspace.configuration import apply_workspace_parameters
from chipcompiler.project.config import ProjectConfig
from chipcompiler.tools.chain import iter_workspace_steps

__all__ = [
    "CommandContext",
    "CommandResult",
    "ProjectDoctorInput",
    "ProjectReconcileInput",
    "WorkspaceCheckInput",
    "WorkspaceCreateInput",
    "WorkspaceForkInput",
    "WorkspaceRefreshInput",
    "_create",
    "_execute",
    "_fork",
    "_plan",
    "aggregate",
    "apply_workspace_parameters",
    "effective_config",
    "iter_workspace_steps",
    "preview",
    "project_doctor",
    "project_reconcile",
    "read_engineering_snapshot_from_directory",
    "readiness",
    "refresh_workspace",
    "repair",
    "run",
    "validate_effective",
    "workspace_check",
    "workspace_context",
    "workspace_fork",
]


def readiness(
    checks: Checks,
    steps: Sequence[PlannedStep | WorkspaceStep],
    path: Path,
    *,
    ws: Workspace | None = None,
    cfg: ProjectConfig | None = None,
) -> None:
    preflight.readiness(checks, steps, path, ws=ws, cfg=cfg, run=inspection().resources)


def workspace_check(ctx: CommandContext, mode: str = "fast", *, locked: bool = False) -> dict:
    return preflight.workspace_check(ctx, mode, locked=locked, inspection=inspection())


def aggregate(ctx: CommandContext, bundle: Path | None = None, *, locked: bool = False) -> dict:
    return reports.aggregate(ctx, bundle, locked=locked, inspection=inspection())


def preview(ctx: CommandContext, request: WorkspaceCreateInput | WorkspaceForkInput) -> dict:
    return plans.preview(
        ctx, preview_request(request), inspection=inspection(), validator=validate_project_config
    )


def repair(
    ctx: CommandContext,
    request: WorkspaceCheckInput,
    action: str,
    params: dict,
    expected: str | None,
    target: str | None,
    *,
    apply: bool,
) -> tuple[dict, int]:
    return repairs.repair(
        ctx,
        action,
        params,
        expected,
        target,
        apply=apply,
        inspection=inspection(),
        operations=repair_operations(request),
    )


def _create(
    checks: Checks, ctx: CommandContext, request: WorkspaceCreateInput, path: Path
) -> list[str]:
    return plans._create(
        checks, ctx, preview_request(request), path, inspection(), validate_project_config
    )


def _fork(
    checks: Checks, ctx: CommandContext, request: WorkspaceForkInput, path: Path
) -> tuple[list[str], list[str]]:
    return plans._fork(
        checks, ctx, preview_request(request), path, inspection(), validate_project_config
    )


def _plan(
    ctx: CommandContext, action: str, params: dict, target: str | None, diagnostics: list[dict]
) -> repairs.Plan:
    return repairs._plan(ctx, action, params, target, diagnostics, inspection())


def _execute(
    ctx: CommandContext,
    request: WorkspaceCheckInput,
    action: str,
    target: str | None,
    plan: repairs.Plan,
) -> CommandResult:
    result = repairs._execute(ctx, repair_operations(request), action, target, plan)
    return result if isinstance(result, CommandResult) else CommandResult.ok([])
