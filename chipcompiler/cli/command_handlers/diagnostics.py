"""Supply application services and translate invocation options for diagnostic workflows."""

from typing import overload

from chipcompiler.cli.core.inputs import (
    ProjectDoctorInput,
    ProjectReconcileInput,
    WorkspaceCheckInput,
    WorkspaceCreateInput,
    WorkspaceForkInput,
    WorkspaceRefreshInput,
)
from chipcompiler.cli.core.types import CommandContext
from chipcompiler.cli.project import run_preflight
from chipcompiler.diagnostics.workflows.ports import (
    CreateRequest,
    ForkRequest,
    Inspection,
    RepairOperations,
)
from chipcompiler.tools.chain import iter_workspace_steps
from chipcompiler.tools.yosys.hierarchy import check_hierarchy


def inspection() -> Inspection:
    return Inspection(run_preflight, iter_workspace_steps, check_hierarchy)


@overload
def preview_request(request: WorkspaceCreateInput) -> CreateRequest: ...


@overload
def preview_request(request: WorkspaceForkInput) -> ForkRequest: ...


def preview_request(
    request: WorkspaceCreateInput | WorkspaceForkInput,
) -> CreateRequest | ForkRequest:
    if isinstance(request, WorkspaceForkInput):
        return ForkRequest(
            request.workspace,
            request.target_workspace,
            request.from_step,
            request.to_step,
            request.bounded,
        )
    return CreateRequest(
        workspace=request.workspace,
        path=request.path,
        from_step=request.from_step,
        to_step=request.to_step,
        preset=request.preset,
        skip=request.skip,
        insert=request.insert,
        param_set=request.param_set,
    )


def repair_operations(request: WorkspaceCheckInput) -> RepairOperations[CommandContext]:
    from chipcompiler.cli.command_handlers import project_doctor, workspace_fork
    from chipcompiler.cli.command_handlers.param_edit import workspace_context
    from chipcompiler.cli.command_handlers.project_config import project_reconcile
    from chipcompiler.cli.command_handlers.workspace import refresh_workspace
    from chipcompiler.cli.core.invocation import build_context
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
    from chipcompiler.engine.workspace.configuration import apply_workspace_parameters

    def revision(directory: str) -> int:
        return read_engineering_snapshot_from_directory(directory)["workspaceRevision"]

    return RepairOperations(
        rebuild_context=lambda: build_context(request),
        workspace_context=workspace_context,
        doctor=lambda ctx: project_doctor.project_doctor(
            ProjectDoctorInput(request.output, request.project, fix=True), ctx
        ),
        reconcile=lambda ctx: project_reconcile(
            ProjectReconcileInput(request.output, request.project, no_wait=True), ctx
        ),
        refresh=lambda ctx: refresh_workspace(
            WorkspaceRefreshInput(request.output, request.project, ctx.run_id or "", no_wait=True),
            ctx,
        ),
        fork=lambda ctx, target, start, values: workspace_fork.fork(
            ctx,
            source_id=ctx.run_id or "",
            source_dir=ctx.run_dir,
            target_id=target,
            from_step=start,
            to_step="",
            no_wait=True,
            parameters=values,
        ),
        revision=revision,
        apply_parameters=apply_workspace_parameters,
    )
