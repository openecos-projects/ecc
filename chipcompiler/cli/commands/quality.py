"""Project tuning and its compatible report alias share one read-only command."""

import json
from typing import Annotated

import typer

from chipcompiler.cli.core.options import JsonOption, PlainOption, ProjectOption


def quality_cmd(
    *,
    project: ProjectOption = None,
    workspace: Annotated[
        str | None, typer.Option("--workspace", help="Declared workspace ID")
    ] = None,
    compare: Annotated[str | None, typer.Option("--compare", help="Sibling workspace ID")] = None,
    overrides: Annotated[
        list[str] | None, typer.Option("--set", help="Preview KEY=VALUE, repeatable")
    ] = None,
    objectives: Annotated[
        list[str] | None, typer.Option("--objective", help="Metric ID, up to three")
    ] = None,
    constraints: Annotated[
        list[str] | None,
        typer.Option("--constraint", help="JSON object with metric, operator, value and unit"),
    ] = None,
    expected_revision: Annotated[
        int | None, typer.Option("--expected-revision", hidden=True)
    ] = None,
    history_limit: Annotated[
        int, typer.Option("--history-limit", help="Other project workspaces to inspect (1-64)")
    ] = 16,
    refresh_index: Annotated[
        bool,
        typer.Option(
            "--refresh-index", help="Explicitly replace the bounded project summary in analysis/"
        ),
    ] = False,
    clear_index: Annotated[
        bool, typer.Option("--clear-index", help="Remove only the recognized project tuning index")
    ] = False,
    plain: PlainOption = False,
    json_output: JsonOption = False,
) -> None:
    """Compare measured PPA and preview parameter changes and resource costs.

    Uses committed workspace results. Leaves parameters and runs untouched.
    See 'ecc doc tuning' for objectives, constraints and examples.
    """
    from chipcompiler.cli.command_handlers.quality import review
    from chipcompiler.cli.rendering.quality import quality_text

    if plain and json_output:
        raise typer.BadParameter("--plain and --json cannot be used together")
    result = review(
        project=project,
        workspace=workspace,
        compare=compare,
        overrides=overrides or [],
        objectives=objectives or [],
        constraints=constraints or [],
        expected_revision=expected_revision,
        history_limit=history_limit,
        refresh_index=refresh_index,
        clear_index=clear_index,
    )
    record = result.records[0]
    if json_output:
        typer.echo(json.dumps(result.records, allow_nan=False, separators=(",", ":")))
    elif result.exit_code:
        typer.echo(f"{record['error']}  {record['message']}")
    else:
        typer.echo(quality_text(record["quality"]))
    if result.exit_code:
        raise typer.Exit(result.exit_code)
