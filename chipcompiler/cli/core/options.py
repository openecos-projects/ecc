from typing import Annotated

import typer

ProjectOption = Annotated[
    str | None,
    typer.Option("--project", help="Project directory (default: current project directory)"),
]
PlainOption = Annotated[bool, typer.Option("--plain")]
JsonOption = Annotated[bool, typer.Option("--json")]
WorkspaceOption = Annotated[
    str | None,
    typer.Option(
        "--workspace", help="Managed workspace name or absolute path (default: current workspace)"
    ),
]
StepSubprocessOption = Annotated[
    bool | None,
    typer.Option(
        "--step-subprocess/--no-step-subprocess",
        help="Allow independent checks to run in parallel; saved in this workspace",
    ),
]
ExpectedRevisionOption = Annotated[
    int | None, typer.Option("--expected-revision", min=1, hidden=True)
]
CommandIdOption = Annotated[str, typer.Option("--command-id", hidden=True)]
NoWaitOption = Annotated[bool, typer.Option("--no-wait", hidden=True)]
