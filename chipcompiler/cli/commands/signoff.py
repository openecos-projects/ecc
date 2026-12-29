from typing import Annotated

import typer

from chipcompiler.cli.command_handlers import signoff as signoff_handlers
from chipcompiler.cli.command_handlers import signoff_check
from chipcompiler.cli.core.apps import create_app
from chipcompiler.cli.core.inputs import (
    SignoffCheckInput,
    SignoffExportInput,
    SignoffInspectInput,
    output_options,
    project_options,
)
from chipcompiler.cli.core.invocation import execute_command
from chipcompiler.cli.core.options import (
    ExpectedRevisionOption,
    JsonOption,
    NoWaitOption,
    PlainOption,
    ProjectOption,
    WorkspaceOption,
)

signoff_app = create_app(help="Inspect and export signoff packages")


def _finish(subcommand: str, command_input, handler) -> None:
    execute_command(
        "signoff",
        command_input,
        handler,
        render_key=f"signoff:{subcommand}",
        read_only=subcommand in {"inspect", "check"},
    )


@signoff_app.command("inspect", help="Review signoff package readiness")
def inspect_cmd(
    *,
    resolve_lineage: Annotated[
        bool,
        typer.Option(
            "--resolve-lineage/--no-resolve-lineage",
            help="Resolve hash-verified upstream deliverables from ancestor workspaces",
        ),
    ] = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    command_input = SignoffInspectInput(
        output=output_options(plain=plain, json_output=json_output),
        project=project_options(project),
        workspace=workspace,
        resolve_lineage=resolve_lineage,
    )
    _finish("inspect", command_input, signoff_handlers.inspect)


@signoff_app.command(
    "check",
    help=(
        "Evaluate signoff quality gates. Exit code mirrors the payload status: "
        "0 = pass, 6 = a required gate failed, 7 = a required gate is unknown "
        "(missing or ambiguous evidence). Stale LEC proofs fail the physical gate."
    ),
)
def check_cmd(
    *,
    profile: Annotated[str, typer.Option("--profile", help="Signoff gate profile")] = "rtl2gds",
    resolve_lineage: Annotated[
        bool,
        typer.Option(
            "--resolve-lineage/--no-resolve-lineage",
            help="Resolve hash-verified upstream gates from ancestor workspaces",
        ),
    ] = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    command_input = SignoffCheckInput(
        output=output_options(plain=plain, json_output=json_output),
        project=project_options(project),
        workspace=workspace,
        profile=profile,
        resolve_lineage=resolve_lineage,
    )
    from chipcompiler.project.records.journal import read_without_recovery

    with read_without_recovery():
        _finish("check", command_input, signoff_check.check)


@signoff_app.command("export", help="Export the signoff package as a tar.gz archive")
def export_cmd(
    *,
    output_path: Annotated[str, typer.Option("--output", "-o", help="Archive destination path")],
    include_debug: Annotated[
        bool,
        typer.Option("--include-debug", help="Include debug artifacts in the package"),
    ] = False,
    resolve_lineage: Annotated[
        bool,
        typer.Option(
            "--resolve-lineage/--no-resolve-lineage",
            help="Resolve hash-verified upstream deliverables from ancestor workspaces",
        ),
    ] = True,
    expected_revision: ExpectedRevisionOption = None,
    no_wait: NoWaitOption = False,
    additional_files: Annotated[str | None, typer.Option("--additional-files")] = None,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
) -> None:
    command_input = SignoffExportInput(
        output=output_options(plain=plain),
        project=project_options(project),
        workspace=workspace,
        output_path=output_path,
        include_debug=include_debug,
        expected_revision=expected_revision,
        no_wait=no_wait,
        additional_files=additional_files,
        resolve_lineage=resolve_lineage,
    )
    _finish("export", command_input, signoff_handlers.export)
