"""Commands operating on declared managed workspaces."""

import json
from pathlib import Path
from typing import Annotated, Literal

import typer

from chipcompiler.cli.command_handlers import project as project_handlers
from chipcompiler.cli.command_handlers import workspace as workspace_handlers
from chipcompiler.cli.command_handlers import workspace_execution as workspace_execution_handlers
from chipcompiler.cli.command_handlers import workspace_fork as workspace_fork_handlers
from chipcompiler.cli.core.apps import create_app
from chipcompiler.cli.core.inputs import (
    WorkspaceArchiveInput,
    WorkspaceCheckInput,
    WorkspaceCreateInput,
    WorkspaceDeleteInput,
    WorkspaceExecutionInput,
    WorkspaceForkInput,
    WorkspaceImportInput,
    WorkspaceListInput,
    WorkspaceReconcileDeletesInput,
    WorkspaceRefreshInput,
    WorkspaceResetFlowInput,
    output_options,
    project_options,
)
from chipcompiler.cli.core.invocation import execute_command
from chipcompiler.cli.core.options import (
    CommandIdOption,
    ExpectedRevisionOption,
    JsonOption,
    NoWaitOption,
    PlainOption,
    ProjectOption,
    StepSubprocessOption,
)

workspace_app = create_app(help="List or manage workspaces")


def _inspect(command_input):
    from chipcompiler.cli.command_handlers.diagnostics import inspection, preview_request
    from chipcompiler.cli.core.invocation import build_context
    from chipcompiler.cli.project.config import validate_project_config
    from chipcompiler.cli.rendering.diagnostic import display
    from chipcompiler.diagnostics.workflows.preflight import workspace_check
    from chipcompiler.diagnostics.workflows.preview import preview
    from chipcompiler.project.records.import_journal import read_without_recovery

    with read_without_recovery():
        ctx = build_context(command_input)
        if isinstance(command_input, WorkspaceCheckInput):
            report = workspace_check(ctx, command_input.mode, inspection=inspection())
            ready = report["status"] != "blocked"
        else:
            report = preview(
                ctx,
                preview_request(command_input),
                inspection=inspection(),
                validator=validate_project_config,
            )
            ready = report["ready"]
    display(report, json_output=command_input.output.json)
    raise typer.Exit(0 if ready else 1)


@workspace_app.command("check")
def check_cmd(
    workspace: Annotated[str | None, typer.Argument()] = None,
    *,
    mode: Annotated[Literal["fast", "deep"], typer.Option("--mode")] = "fast",
    project: ProjectOption = None,
    json_output: JsonOption = False,
    plain: PlainOption = False,
) -> None:
    """Check the inputs and environment required by this workspace's flow."""
    _inspect(
        WorkspaceCheckInput(
            output_options(plain=plain, json_output=json_output),
            project_options(project),
            workspace,
            mode,
        )
    )


@workspace_app.command("repair")
def repair_cmd(
    workspace: Annotated[str | None, typer.Argument()] = None,
    *,
    action: Annotated[str, typer.Option("--action")],
    params: Annotated[str, typer.Option("--params")] = "{}",
    expected_fingerprint: Annotated[str | None, typer.Option("--expected-fingerprint")] = None,
    target_workspace: Annotated[str | None, typer.Option("--target-workspace")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    apply: Annotated[bool, typer.Option("--apply")] = False,
    report: Annotated[Path | None, typer.Option("--report")] = None,
    project: ProjectOption = None,
    json_output: JsonOption = False,
    plain: PlainOption = False,
) -> None:
    """Preview a repair, or apply it and verify the resulting workspace."""
    from chipcompiler.cli.command_handlers.diagnostics import inspection, repair_operations
    from chipcompiler.cli.core.invocation import build_context
    from chipcompiler.diagnostics.workflows.repair import repair
    from chipcompiler.project.records.import_journal import read_without_recovery

    request = WorkspaceCheckInput(
        output_options(plain=plain, json_output=json_output),
        project_options(project),
        workspace,
        no_wait=True,
    )
    try:
        if dry_run and apply:
            raise ValueError("--dry-run and --apply are mutually exclusive")
        values = json.loads(params)
        with read_without_recovery():
            ctx = build_context(request)
        result, code = repair(
            ctx,
            action,
            values,
            expected_fingerprint,
            target_workspace,
            apply=apply,
            inspection=inspection(),
            operations=repair_operations(request),
        )
    except BlockingIOError as exc:
        result, code = (
            {
                "schema_version": 1,
                "action": action,
                "status": "rejected",
                "error": "workspace_busy",
                "reason": str(exc),
            },
            20,
        )
    except ValueError as exc:
        result, code = (
            {
                "schema_version": 1,
                "action": action,
                "status": "rejected",
                "error": "invalid_repair_plan",
                "reason": str(exc),
            },
            1,
        )
    body = json.dumps(result, indent=2)
    if report is not None:
        from chipcompiler.utility.file import write_text_atomic

        try:
            write_text_atomic(report, body + "\n")
        except OSError as exc:
            result.update(report_error=str(exc))
            body, code = json.dumps(result, indent=2), code or 1
    if json_output or plain:
        typer.echo(body)
    else:
        typer.echo(f"{action}  {result['status']}")
        for entry in [
            *result.get("changes", []),
            *result.get("warnings", []),
            result.get("command"),
            result.get("reason") or result.get("error"),
        ]:
            if entry:
                typer.echo(entry)
    raise typer.Exit(code)


@workspace_app.command("list")
def list_cmd(
    *,
    project: ProjectOption = None,
    json_output: JsonOption = False,
    plain: PlainOption = False,
) -> None:
    """List the workspaces declared in project.json."""
    execute_command(
        "workspace",
        WorkspaceListInput(
            output=output_options(plain=plain, json_output=json_output),
            project=project_options(project),
        ),
        workspace_handlers.list_workspaces,
        render_key="workspace:list",
        read_only=True,
    )


@workspace_app.command("execution")
def execution_cmd(
    workspace: Annotated[str, typer.Argument(help="Workspace ID")],
    *,
    project: ProjectOption = None,
    step_subprocess: StepSubprocessOption = None,
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    plain: PlainOption = False,
) -> None:
    """Show or change execution mode in home/flow.json without resetting results."""
    execute_command(
        "workspace",
        WorkspaceExecutionInput(
            output=output_options(plain=plain),
            project=project_options(project),
            workspace=workspace,
            step_subprocess=step_subprocess,
            expected_revision=expected_revision,
            command_id=command_id,
            no_wait=no_wait,
        ),
        workspace_execution_handlers.workspace_execution,
    )


@workspace_app.command("reconcile-deletes")
def reconcile_deletes_cmd(
    *,
    project: ProjectOption = None,
    no_wait: NoWaitOption = False,
    plain: PlainOption = False,
) -> None:
    command_input = WorkspaceReconcileDeletesInput(
        output=output_options(plain=plain),
        project=project_options(project),
        no_wait=no_wait,
    )
    execute_command("workspace", command_input, workspace_handlers.reconcile_workspace_deletes)


@workspace_app.command("fork")
def fork_cmd(
    *,
    source_workspace: Annotated[
        str | None, typer.Argument(help="Workspace to fork (chosen in the terminal when omitted)")
    ] = None,
    target_workspace: Annotated[
        str | None,
        typer.Argument(help="New Workspace ID (without it, the fork is chosen in the terminal)"),
    ] = None,
    project: ProjectOption = None,
    from_step: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="Rerun from STEP, keeping steps before it "
            "(omitting --from resets all steps for a full rerun)",
        ),
    ] = None,
    to_step: Annotated[
        str | None, typer.Option("--to", help="End the requested range at STEP (inclusive)")
    ] = None,
    bounded: Annotated[
        bool,
        typer.Option(
            "--bounded",
            help="Force bounded range mode even when --to reaches harden",
        ),
    ] = False,
    step_subprocess: StepSubprocessOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    json_output: JsonOption = False,
    plain: PlainOption = False,
) -> None:
    """Fork a workspace into a new one that continues from a step.

    The new workspace inherits the source parameters. Without --from, all
    steps are reset for a full rerun. With --from, earlier results are kept
    unless --to selects a bounded range. A terminal --to harden keeps earlier
    results unless --bounded is given. The source is not modified, and
    project.json records which workspace and step the fork came from.

    Without TARGET, a terminal picker asks for the source (unless given),
    the step and the name, and can then open the parameter editor on the new
    workspace. Scripts and agents pass SOURCE and TARGET.
    """
    command_input = WorkspaceForkInput(
        output=output_options(plain=plain, json_output=json_output),
        project=project_options(project),
        workspace=source_workspace,
        target_workspace=target_workspace,
        from_step=from_step,
        to_step=to_step,
        bounded=True if bounded else None,
        step_subprocess=step_subprocess,
        command_id=command_id,
        no_wait=no_wait,
    )
    if dry_run:
        _inspect(command_input)
    execute_command("workspace", command_input, workspace_fork_handlers.fork_workspace)


# The former name, still run by ECOS Studio's pinned ECC runtime integration.
workspace_app.command("derive", hidden=True)(fork_cmd)


@workspace_app.command("archive")
def archive_cmd(
    *,
    workspace: Annotated[str, typer.Argument(help="Workspace ID")],
    project: ProjectOption = None,
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    plain: PlainOption = False,
) -> None:
    command_input = WorkspaceArchiveInput(
        output=output_options(plain=plain),
        project=project_options(project),
        workspace=workspace,
        expected_revision=expected_revision,
        command_id=command_id,
        no_wait=no_wait,
    )
    execute_command("workspace", command_input, workspace_handlers.archive_workspace)


@workspace_app.command("delete")
def delete_cmd(
    *,
    workspace: Annotated[str, typer.Argument(help="Workspace ID")],
    project: ProjectOption = None,
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    delete_directory: Annotated[bool, typer.Option("--delete-directory")] = False,
    plain: PlainOption = False,
) -> None:
    command_input = WorkspaceDeleteInput(
        output=output_options(plain=plain),
        project=project_options(project),
        workspace=workspace,
        expected_revision=expected_revision,
        command_id=command_id,
        no_wait=no_wait,
        delete_directory=delete_directory,
    )
    execute_command("workspace", command_input, workspace_handlers.delete_workspace)


@workspace_app.command("reset-flow")
def reset_flow_cmd(
    *,
    workspace: Annotated[str, typer.Argument(help="Workspace ID")],
    project: ProjectOption = None,
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    plain: PlainOption = False,
) -> None:
    command_input = WorkspaceResetFlowInput(
        output=output_options(plain=plain),
        project=project_options(project),
        workspace=workspace,
        expected_revision=expected_revision,
        command_id=command_id,
        no_wait=no_wait,
    )
    execute_command("workspace", command_input, workspace_handlers.reset_workspace_flow)


@workspace_app.command("create")
def create_cmd(
    *,
    workspace: Annotated[str, typer.Argument(help="Workspace ID to create")],
    project: ProjectOption = None,
    path: Annotated[str | None, typer.Option("--path")] = None,
    from_step: Annotated[str | None, typer.Option("--from")] = None,
    to_step: Annotated[str | None, typer.Option("--to")] = None,
    preset: Annotated[str | None, typer.Option("--preset")] = None,
    skip: Annotated[list[str] | None, typer.Option("--skip")] = None,
    insert: Annotated[list[str] | None, typer.Option("--insert")] = None,
    param_set: Annotated[list[str] | None, typer.Option("--set")] = None,
    step_subprocess: StepSubprocessOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    json_output: JsonOption = False,
    plain: PlainOption = False,
) -> None:
    command_input = WorkspaceCreateInput(
        output=output_options(plain=plain, json_output=json_output),
        project=project_options(project),
        workspace=workspace,
        path=path,
        from_step=from_step,
        to_step=to_step,
        preset=preset,
        skip=tuple(skip or ()),
        insert=tuple(insert or ()),
        param_set=tuple(param_set or ()),
        step_subprocess=step_subprocess,
        command_id=command_id,
        no_wait=no_wait,
    )
    if dry_run:
        _inspect(command_input)
    execute_command("workspace", command_input, project_handlers.create_workspace)


@workspace_app.command("import")
def import_cmd(
    *,
    workspace: Annotated[str, typer.Argument(help="Workspace ID to register")],
    path: Annotated[
        str,
        typer.Option("--path", help="Exact absolute directory of an existing workspace"),
    ],
    project: ProjectOption = None,
    no_wait: NoWaitOption = False,
    plain: PlainOption = False,
) -> None:
    """Register an existing workspace without changing or running it.

    The workspace remains at its current directory. Future commands select it
    by WORKSPACE through the owning project's `project.json`.
    """
    command_input = WorkspaceImportInput(
        output=output_options(plain=plain),
        project=project_options(project),
        workspace=workspace,
        path=path,
        no_wait=no_wait,
    )
    execute_command("workspace", command_input, workspace_handlers.import_workspace)


@workspace_app.command("refresh")
def refresh_cmd(
    *,
    workspace: Annotated[str, typer.Argument(help="Declared workspace name")],
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Overwrite hand-edited config/*.json without asking",
        ),
    ] = False,
    keep_backup: Annotated[
        bool,
        typer.Option(
            "--keep-backup",
            help="Keep the replaced workspace as an archived .replace-backup-* directory",
        ),
    ] = False,
    project: ProjectOption = None,
    step_subprocess: StepSubprocessOption = None,
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    plain: PlainOption = False,
) -> None:
    """Recreate a workspace from ecc.toml without running it.

    Rebuilds the generated configuration from `ecc.toml` and the PDK; manual
    edits to `config/*.json` are overwritten. When a change since the last
    derivation is detected, refresh refuses and lists the modified files
    unless --force is given. The workspace hub `home/params.toml` keeps four
    sections: `[design]`, `[pdk]`, `[flow]`, and `[params]`. `pdk.*` path
    changes cannot be applied with `ecc param set --workspace`; edit
    `ecc.toml` and refresh instead. With --keep-backup the replaced tree is
    kept as a sibling `.<name>.replace-backup-<N>` directory and registered
    in `project.json` as an archived workspace.

    See 'ecc doc config' for the full reference.
    """
    command_input = WorkspaceRefreshInput(
        output=output_options(plain=plain),
        project=project_options(project),
        workspace=workspace,
        force=force,
        keep_backup=keep_backup,
        step_subprocess=step_subprocess,
        expected_revision=expected_revision,
        command_id=command_id,
        no_wait=no_wait,
    )
    execute_command(
        "workspace",
        command_input,
        workspace_handlers.refresh_workspace,
        render_key="workspace:refresh",
    )
