"""Commands for isolated Agent optimization candidate execution."""

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import typer

import chipcompiler
from chipcompiler.cli.candidate import operations
from chipcompiler.cli.core.apps import create_app

candidate_app = create_app(help="Execute and manage Agent optimization candidates")

_MAX_REQUEST_BYTES = 65_536


def _require_source(project: Path, workspace: str) -> tuple[Path, str]:
    if not project.is_absolute() or not workspace:
        raise ValueError("A Workspace ID and absolute Project path are required.")
    return project, workspace


def _read_request() -> dict[str, Any]:
    raw = sys.stdin.buffer.read(_MAX_REQUEST_BYTES + 1)
    if len(raw) > _MAX_REQUEST_BYTES:
        raise ValueError("Candidate request exceeds 64 KiB")
    request: Any = json.loads(raw)
    if not isinstance(request, dict) or "workspace_id" in request:
        raise ValueError("Invalid candidate request")
    return request


def _run_action(action: Callable[[], None]) -> None:
    try:
        action()
    except (OSError, ValueError, RuntimeError) as exc:
        operations.emit_record(
            "candidate_error",
            code=getattr(exc, "code", "candidate_error"),
            message=str(exc),
        )
        raise typer.Exit(1) from exc


@candidate_app.command("version")
def version_cmd() -> None:
    typer.echo(json.dumps({"eccVersion": chipcompiler.__version__}))


@candidate_app.command("capabilities")
def capabilities_cmd(
    workspace: Annotated[str, typer.Argument(help="Source Workspace ID.")],
    *,
    project: Annotated[Path, typer.Option("--project", help="Absolute Project root path.")],
) -> None:
    def _execute() -> None:
        source_project, source_workspace = _require_source(project, workspace)
        operations.run_capabilities(source_project, source_workspace)

    _run_action(_execute)


@candidate_app.command("status")
def status_cmd(
    workspace: Annotated[str, typer.Argument(help="Source Workspace ID.")],
    *,
    project: Annotated[Path, typer.Option("--project", help="Absolute Project root path.")],
    candidate: Annotated[str, typer.Option("--candidate", help="Candidate ID.")] = "",
) -> None:
    def _execute() -> None:
        source_project, source_workspace = _require_source(project, workspace)
        operations.run_status(source_project, source_workspace, candidate)

    _run_action(_execute)


@candidate_app.command("operation")
def operation_cmd(
    workspace: Annotated[str, typer.Argument(help="Source Workspace ID.")],
    *,
    project: Annotated[Path, typer.Option("--project", help="Absolute Project root path.")],
    operation_id: Annotated[str, typer.Option("--id", help="Candidate operation ID.")] = "",
    cancel: Annotated[bool, typer.Option("--cancel", help="Request cancellation.")] = False,
) -> None:
    def _execute() -> None:
        source_project, source_workspace = _require_source(project, workspace)
        operations.run_operation(source_project, source_workspace, operation_id, cancel=cancel)

    _run_action(_execute)


@candidate_app.command("rerun")
def rerun_cmd(
    workspace: Annotated[str, typer.Argument(help="Source Workspace ID.")],
    *,
    project: Annotated[Path, typer.Option("--project", help="Absolute Project root path.")],
) -> None:
    def _execute() -> None:
        source_project, source_workspace = _require_source(project, workspace)
        operations.run_rerun(source_project, source_workspace, _read_request())

    _run_action(_execute)


@candidate_app.command("resume")
def resume_cmd(
    workspace: Annotated[str, typer.Argument(help="Source Workspace ID.")],
    *,
    project: Annotated[Path, typer.Option("--project", help="Absolute Project root path.")],
) -> None:
    def _execute() -> None:
        source_project, source_workspace = _require_source(project, workspace)
        operations.run_resume(source_project, source_workspace, _read_request())

    _run_action(_execute)


@candidate_app.command("retain")
def retain_cmd(
    workspace: Annotated[str, typer.Argument(help="Source Workspace ID.")],
    *,
    project: Annotated[Path, typer.Option("--project", help="Absolute Project root path.")],
    candidate: Annotated[str, typer.Option("--candidate", help="Candidate ID.")] = "",
    manifest_sha256: Annotated[
        str, typer.Option("--manifest-sha256", help="Expected candidate manifest SHA-256.")
    ] = "",
    target: Annotated[str, typer.Option("--target", help="Target Workspace ID.")] = "",
) -> None:
    def _execute() -> None:
        source_project, source_workspace = _require_source(project, workspace)
        operations.run_retain(
            source_project,
            source_workspace,
            candidate_id=candidate,
            digest=manifest_sha256,
            target_id=target,
        )

    _run_action(_execute)


@candidate_app.command("cleanup")
def cleanup_cmd(
    workspace: Annotated[str, typer.Argument(help="Source Workspace ID.")],
    *,
    project: Annotated[Path, typer.Option("--project", help="Absolute Project root path.")],
    prefix: Annotated[str, typer.Option("--prefix", help="Episode candidate prefix.")] = "",
) -> None:
    def _execute() -> None:
        source_project, source_workspace = _require_source(project, workspace)
        operations.run_cleanup(source_project, source_workspace, prefix)

    _run_action(_execute)
