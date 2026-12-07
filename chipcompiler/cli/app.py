import json
import os
from collections.abc import Sequence
from typing import Annotated

import typer
from typer.core import TyperGroup

from chipcompiler.cli.commands.check_update import register_check_update_command
from chipcompiler.cli.commands.chipview import register_chipview_commands
from chipcompiler.cli.commands.compare import compare_app
from chipcompiler.cli.commands.defview import register_defview_command
from chipcompiler.cli.commands.doc import register_doc_commands
from chipcompiler.cli.commands.doctor import register_doctor_commands
from chipcompiler.cli.commands.edit import edit_app
from chipcompiler.cli.commands.experiments import (
    diagnose_app,
    explore_app,
    reproducible_app,
    sweep_app,
)
from chipcompiler.cli.commands.fe import register_fe_command
from chipcompiler.cli.commands.flow import flow_app
from chipcompiler.cli.commands.gds_view import register_gds_view_commands
from chipcompiler.cli.commands.macro import macro_app
from chipcompiler.cli.commands.mcp import register_mcp_command
from chipcompiler.cli.commands.param import param_app
from chipcompiler.cli.commands.pdk import pdk_app
from chipcompiler.cli.commands.process import process_app
from chipcompiler.cli.commands.project import register_project_commands
from chipcompiler.cli.commands.project_config import project_app
from chipcompiler.cli.commands.report import report_app
from chipcompiler.cli.commands.signoff import signoff_app
from chipcompiler.cli.commands.workspace import workspace_app
from chipcompiler.cli.core.apps import create_app
from chipcompiler.cli.core.version_info import root_version_line, version_payload, version_text
from chipcompiler.cli.inspection.tool_versions import tool_versions

app = create_app(help="ECC - EDA toolchain for RTL-to-GDS flows", add_completion=True)


def version_callback(value: bool) -> None:  # noqa: FBT001 -- typer invokes Option callbacks positionally
    if value:
        typer.echo(root_version_line())
        raise typer.Exit()


@app.callback()
def root_callback(
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            callback=version_callback,
            is_eager=True,
            help="Show ECC version and exit.",
        ),
    ] = None,
) -> None:
    pass


@app.command("version", help="Show ECC runtime, component, and installed tool versions")
def version_cmd(
    *,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit the version and CLI contract as JSON."),
    ] = False,
) -> None:
    payload = version_payload()
    tools = tool_versions()
    if json_output:
        typer.echo(json.dumps({**payload, "tools": tools}))
    else:
        typer.echo(version_text(payload, tools))


register_doc_commands(app)
register_defview_command(app)
register_chipview_commands(app)
register_gds_view_commands(app)


register_project_commands(app)
register_doctor_commands(app)
register_check_update_command(app)
register_fe_command(app)
app.add_typer(param_app, name="param")
app.add_typer(flow_app, name="flow")
app.add_typer(edit_app, name="edit")
app.add_typer(macro_app, name="macro")
app.add_typer(pdk_app, name="pdk")
app.add_typer(project_app, name="project")
app.add_typer(process_app, name="process")
app.add_typer(workspace_app, name="workspace")
app.add_typer(signoff_app, name="signoff")
app.add_typer(report_app, name="report")
app.add_typer(compare_app, name="compare")
app.add_typer(reproducible_app, name="reproducible")
app.add_typer(sweep_app, name="sweep")
app.add_typer(explore_app, name="explore")
app.add_typer(diagnose_app, name="diagnose")
register_mcp_command(app)


def invoke_typer_app(argv: Sequence[str]) -> int:
    if list(argv) == ["--layout-edit-worker"]:
        from chipcompiler.engine.workspace.edit.worker import main as layout_worker

        return layout_worker()
    if list(argv) == ["--ecc-worker", "chipcompiler.engine.step.process"]:
        from chipcompiler.engine.step.process import main as step_worker_main

        return step_worker_main()
    command = typer.main.get_command(app)
    if isinstance(command, TyperGroup):
        # Typer adds standalone commands before subgroups regardless of registration order.
        command.add_command(command.commands.pop("mcp"), "mcp")
    # Shell completion requests carry their arguments in env vars, not argv.
    if not argv and "_ECC_COMPLETE" not in os.environ:
        typer.echo(command.get_help(typer.Context(command, info_name="ecc")), err=True)
        return 1

    try:
        command.main(args=list(argv), prog_name="ecc")
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0
