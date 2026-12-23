"""Typer entry points for workspace layout edits."""

from typing import Annotated

import typer

from chipcompiler.cli.command_handlers.edit import edit
from chipcompiler.cli.core.apps import create_app
from chipcompiler.cli.core.inputs import EditInput, output_options, project_options
from chipcompiler.cli.core.invocation import execute_command
from chipcompiler.cli.core.options import (
    CommandIdOption,
    JsonOption,
    NoWaitOption,
    PlainOption,
    ProjectOption,
    WorkspaceOption,
)

edit_app = create_app(help="Inspect or edit wires and vias in a completed layout.")
pdn_app = create_app(help="Edit power and ground routing.")
net_app = create_app(help="Edit regular routing.")
edit_app.add_typer(pdn_app, name="pdn")
edit_app.add_typer(net_app, name="net")

ExpectedRevisionOption = Annotated[int | None, typer.Option("--expected-revision", hidden=True)]
StepOption = Annotated[str, typer.Option("--step", help="post_floorplan, routing or filler")]
CommitOption = Annotated[bool, typer.Option("--commit-step-output/--no-commit-step-output")]


def _run(action, step, project, workspace, plain, json_output, **kwargs):
    args = EditInput(
        output_options(plain=plain, json_output=json_output),
        project_options(project),
        workspace,
        action,
        step,
        **kwargs,
    )
    execute_command("edit", args, edit, render_key=f"edit:{action}")


@edit_app.command("inspect")
def inspect_cmd(
    *,
    step: StepOption,
    net: Annotated[str | None, typer.Option("--net", help="List shapes on this net.")] = None,
    domain: Annotated[str | None, typer.Option("--domain", help="net or pdn")] = None,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _run(
        "inspect",
        step,
        project,
        workspace,
        plain,
        json_output,
        net=net,
        domain=domain,
    )


@edit_app.command("show")
def show_cmd(
    *,
    step: StepOption,
    fmt: Annotated[str, typer.Option("--format")] = "json",
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _run("show", step, project, workspace, plain, json_output, fmt=fmt)


@edit_app.command("verify")
def verify_cmd(
    path: Annotated[str, typer.Argument(help="Patch JSON file or - for stdin")],
    *,
    step: StepOption,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _run("verify", step, project, workspace, plain, json_output, path=path)


@edit_app.command("apply")
def apply_cmd(
    path: Annotated[str, typer.Argument(help="Patch JSON file or - for stdin")],
    *,
    step: StepOption,
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _run(
        "apply",
        step,
        project,
        workspace,
        plain,
        json_output,
        path=path,
        expected_revision=expected_revision,
        command_id=command_id,
        no_wait=no_wait,
        commit_step_output=commit_step_output,
    )


@edit_app.command("publish-routes")
def publish_routes_cmd(
    *,
    step: StepOption,
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _run(
        "publish-routes",
        step,
        project,
        workspace,
        plain,
        json_output,
        expected_revision=expected_revision,
        command_id=command_id,
        no_wait=no_wait,
    )


@edit_app.command("export")
def export_cmd(
    *,
    step: StepOption,
    output: Annotated[str, typer.Option("--output")],
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Defaults to JSON for ECCDB and Tcl for legacy edits."),
    ] = None,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _run("export", step, project, workspace, plain, json_output, path=output, fmt=fmt)


@edit_app.command("reset")
def reset_cmd(
    *,
    previous: Annotated[
        bool, typer.Option("--previous", help="Undo only the last ECCDB route save.")
    ] = False,
    step: StepOption,
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _run(
        "undo" if previous else "reset",
        step,
        project,
        workspace,
        plain,
        json_output,
        expected_revision=expected_revision,
        command_id=command_id,
        no_wait=no_wait,
        commit_step_output=commit_step_output,
    )


def _single(
    ctx,
    step,
    project,
    workspace,
    plain,
    json_output,
    units,
    expected_revision,
    command_id,
    no_wait,
    commit_step_output,
    **fields,
):
    operation = {key: value for key, value in fields.items() if value is not None}
    operation.update(domain=ctx.parent.info_name, op=ctx.info_name.replace("-", "_"))
    _run(
        "apply",
        step,
        project,
        workspace,
        plain,
        json_output,
        operation=operation,
        units=units,
        expected_revision=expected_revision,
        command_id=command_id,
        no_wait=no_wait,
        commit_step_output=commit_step_output,
    )


@pdn_app.command("add-wire")
@net_app.command("add-wire")
def add_wire(
    ctx: typer.Context,
    *,
    step: StepOption,
    net: Annotated[str, typer.Option()],
    layer: Annotated[str, typer.Option()],
    points: Annotated[str, typer.Option()],
    width: str | None = None,
    net_use: Annotated[str | None, typer.Option("--use", "--net-use")] = None,
    shape: str | None = None,
    status: str | None = None,
    units: str = "um",
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _single(ctx, **ctx.params)


@pdn_app.command("add-via")
@net_app.command("add-via")
def add_via(
    ctx: typer.Context,
    *,
    step: StepOption,
    net: Annotated[str, typer.Option()],
    at: Annotated[str, typer.Option()],
    via_master: str | None = None,
    from_layer: str | None = None,
    to_layer: str | None = None,
    net_use: Annotated[str | None, typer.Option("--use", "--net-use")] = None,
    rows: int | None = None,
    cols: int | None = None,
    status: str | None = None,
    units: str = "um",
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _single(ctx, **ctx.params)


@pdn_app.command("move-wire")
@net_app.command("move-wire")
def move_wire(
    ctx: typer.Context,
    *,
    step: StepOption,
    dx: str | None = None,
    dy: str | None = None,
    new_points: str | None = None,
    shape_id: int | None = None,
    net: str | None = None,
    layer: str | None = None,
    bbox: str | None = None,
    units: str = "um",
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _single(ctx, **ctx.params)


@pdn_app.command("resize-wire")
@net_app.command("resize-wire")
def resize_wire(
    ctx: typer.Context,
    *,
    step: StepOption,
    new_width: str | None = None,
    new_points: str | None = None,
    new_bbox: str | None = None,
    shape_id: int | None = None,
    net: str | None = None,
    layer: str | None = None,
    bbox: str | None = None,
    units: str = "um",
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _single(ctx, **ctx.params)


@pdn_app.command("move-via")
@net_app.command("move-via")
def move_via(
    ctx: typer.Context,
    *,
    step: StepOption,
    at: str | None = None,
    dx: str | None = None,
    dy: str | None = None,
    shape_id: int | None = None,
    net: str | None = None,
    layer: str | None = None,
    bbox: str | None = None,
    units: str = "um",
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _single(ctx, **ctx.params)


@pdn_app.command("remove-wire")
@net_app.command("remove-wire")
def remove_wire(
    ctx: typer.Context,
    *,
    step: StepOption,
    shape_id: int | None = None,
    net: str | None = None,
    layer: str | None = None,
    bbox: str | None = None,
    units: str = "um",
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _single(ctx, **ctx.params)


@pdn_app.command("remove-via")
@net_app.command("remove-via")
def remove_via(
    ctx: typer.Context,
    *,
    step: StepOption,
    shape_id: int | None = None,
    net: str | None = None,
    layer: str | None = None,
    bbox: str | None = None,
    units: str = "um",
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _single(ctx, **ctx.params)


@pdn_app.command("set-status")
@net_app.command("set-status")
def set_status(
    ctx: typer.Context,
    *,
    step: StepOption,
    status: Annotated[str, typer.Option()],
    shape_id: int | None = None,
    net: str | None = None,
    layer: str | None = None,
    bbox: str | None = None,
    units: str = "um",
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    commit_step_output: CommitOption = True,
    project: ProjectOption = None,
    workspace: WorkspaceOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    _single(ctx, **ctx.params)
