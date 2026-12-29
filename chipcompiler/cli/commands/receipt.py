"""Public command for a shareable workspace receipt."""

from pathlib import Path
from typing import Annotated, Literal

import typer


def receipt(
    *,
    workspace: Annotated[
        Path, typer.Option("--workspace", exists=True, file_okay=False, resolve_path=True)
    ],
    format_: Annotated[Literal["markdown", "json"], typer.Option("--format")] = "markdown",
    output: Annotated[Path | None, typer.Option("--output", dir_okay=False)] = None,
) -> None:
    """Summarize a saved experiment and its evidence without running any steps."""
    from chipcompiler.cli.command_handlers.receipt import render_receipt

    try:
        text = render_receipt(workspace, format_)
        if output is None:
            typer.echo(text)
        else:
            with output.open("x", encoding="utf-8") as stream:
                stream.write(text + "\n")
    except FileExistsError as exc:
        raise typer.BadParameter("Choose a new receipt file.", param_hint="--output") from exc
    except OSError as exc:
        raise typer.BadParameter("Cannot read the workspace or write the receipt.") from exc
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--workspace") from exc
