"""ECC CLI root application & single CLI Boundary Guard (ADR-D3 / S7)."""

import json
import os
import sys
from collections.abc import Mapping, Sequence
from typing import Annotated, Literal

import click
import typer

from chipcompiler.cli.commands.area import area_estimate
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
from chipcompiler.cli.commands.param import param_app
from chipcompiler.cli.commands.pdk import pdk_app
from chipcompiler.cli.commands.process import process_app
from chipcompiler.cli.commands.project import register_project_commands
from chipcompiler.cli.commands.project_config import project_app
from chipcompiler.cli.commands.receipt import receipt
from chipcompiler.cli.commands.report import report_app
from chipcompiler.cli.commands.signoff import signoff_app
from chipcompiler.cli.commands.timing import timing_estimate
from chipcompiler.cli.commands.workspace import workspace_app
from chipcompiler.cli.core.apps import create_app
from chipcompiler.cli.core.exit_codes import (
    EXIT_ERROR,
    EXIT_USAGE_ERROR,
)
from chipcompiler.cli.core.version_info import root_version_line, version_payload, version_text
from chipcompiler.cli.inspection.tool_versions import tool_versions
from chipcompiler.diagnostics.core.model import (
    EccError,
    StepDiagnosticError,
    build_diagnostic_record,
    build_ecos_error,
)
from chipcompiler.diagnostics.core.privacy import project_ecos_error_for_audience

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


@app.command("version", help="Show ECC runtime version and protocol contract")
def version_cmd(
    *,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit the strict 7-field ADR-D7 version contract as JSON."),
    ] = False,
) -> None:
    payload = version_payload()
    if json_output:
        typer.echo(json.dumps(payload))
    else:
        tools = tool_versions()
        typer.echo(version_text(payload, tools))


def capabilities_cmd(
    *,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit structured capabilities and tool index as JSON."),
    ] = False,
) -> None:
    from chipcompiler.data.flow.catalog import build_capabilities_payload

    payload = build_capabilities_payload()
    if json_output:
        typer.echo(json.dumps(payload))
    else:
        typer.echo(
            f"ECC capabilities ({len(payload['tools'])} tools, {len(payload['flows'])} flows)"
        )
        for tool in payload["tools"]:
            ownership = tool.get("ownership") or tool.get("kind") or "unknown"
            provides = tool.get("provides")
            if isinstance(provides, list) and provides:
                caps = [
                    f"{entry['capability']}@{entry['major']}"
                    if "major" in entry
                    else str(entry["capability"])
                    for entry in provides
                    if isinstance(entry, Mapping) and "capability" in entry
                ]
            else:
                caps = tool.get("capabilities") or ()
            typer.echo(f"  - {tool['tool_id']} ({ownership}): {', '.join(caps)}")


def repro_cmd(
    attempt_id: Annotated[str, typer.Argument(help="Target attempt_id to reproduce")],
    *,
    workspace: Annotated[
        str | None, typer.Option("--workspace", "-w", help="Workspace directory")
    ] = None,
    invocation: Annotated[
        str | None, typer.Option("--invocation", help="Specific invocation_id")
    ] = None,
    out: Annotated[
        str | None, typer.Option("--out", help="Isolated sandbox output directory")
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Inspect repro-manifest without executing")
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit structured JSON result")
    ] = False,
) -> None:
    from pathlib import Path

    from chipcompiler.runtime.supervisor.repro import run_repro

    ws_path = Path(workspace or ".").resolve()
    out_path = Path(out).resolve() if out else None
    result = run_repro(
        ws_path, attempt_id, invocation_id=invocation, out_dir=out_path, dry_run=dry_run
    )
    if json_output:
        typer.echo(json.dumps(result))
    else:
        typer.echo(
            f"Repro {result['status']}: attempt={attempt_id} sandbox={result.get('sandbox_dir')}"
        )
    if (
        result["status"] not in {"ok", "dry_run", "passed", "reproduced"}
        or result.get("workspace_mutated") is True
    ):
        raise typer.Exit(code=int(result.get("exit_code", EXIT_ERROR)))


register_doc_commands(app)
register_defview_command(app)
register_chipview_commands(app)
register_gds_view_commands(app)


register_project_commands(app)
register_doctor_commands(app)
register_check_update_command(app)
register_fe_command(app)
app.command("receipt")(receipt)
app.command("area-estimate")(area_estimate)
app.command("timing-estimate")(timing_estimate)
app.command("capabilities", help="Show discovered tool adapters, capabilities, and flow catalog")(
    capabilities_cmd
)
app.command(
    "repro",
    help="Deterministically reproduce a quarantined attempt invocation in an isolated sandbox",
)(repro_cmd)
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


def _emit_boundary_error(envelope: Mapping[str, object], *, want_json: bool) -> None:
    projected = project_ecos_error_for_audience(envelope, "cli_user")
    if want_json:
        typer.echo(json.dumps({"ecos_error": projected}))
    else:
        typer.echo(f"Error [{projected['code']}]: {projected['message']}", err=True)


def invoke_typer_app(argv: Sequence[str]) -> int:
    if list(argv) == ["--layout-edit-worker"]:
        from chipcompiler.engine.workspace.edit.worker import main as layout_worker

        return layout_worker()
    if list(argv) == ["--ecc-worker", "chipcompiler.engine.step.process"]:
        from chipcompiler.engine.step.process import main as step_worker_main

        return step_worker_main()

    want_json = "--json" in argv and "--plain" not in argv
    command = typer.main.get_command(app)
    # Shell completion requests carry their arguments in env vars, not argv.
    if not argv and "_ECC_COMPLETE" not in os.environ:
        typer.echo(command.get_help(typer.Context(command, info_name="ecc")), err=True)
        return 1

    click_mod = getattr(typer, "_click", click)
    exit_exc_types = (
        click.exceptions.Exit,
        getattr(click_mod.exceptions, "Exit", click.exceptions.Exit),
        typer.Exit,
    )
    usage_exc_types = (
        click.UsageError,
        getattr(click_mod.exceptions, "UsageError", click.UsageError),
    )
    click_exc_types = (
        click.ClickException,
        getattr(click_mod.exceptions, "ClickException", click.ClickException),
    )

    try:
        # Single CLI Boundary Guard: disable standalone_mode so Click/Typer exceptions
        # route through our unified presenter and never leak bare tracebacks in --json mode.
        rv = command.main(args=list(argv), prog_name="ecc", standalone_mode=False)
        return int(rv) if isinstance(rv, int) else 0
    except exit_exc_types as exc:
        return int(getattr(exc, "exit_code", 0) or 0)
    except SystemExit as exc:
        return int(exc.code or 0) if isinstance(exc.code, int) else EXIT_ERROR
    except usage_exc_types as exc:
        if want_json:
            env = build_ecos_error(
                code="cli.usage_error",
                message=exc.format_message(),
                category="validation",
                retryable=False,
                retry_mode="with_changes",
            )
            _emit_boundary_error(env, want_json=True)
        else:
            exc.show(file=sys.stderr)
        return EXIT_USAGE_ERROR
    except click_exc_types as exc:
        if want_json:
            env = build_ecos_error(
                code="cli.command_error",
                message=exc.format_message(),
                category="validation",
                retryable=False,
                retry_mode="with_changes",
            )
            _emit_boundary_error(env, want_json=True)
        else:
            exc.show(file=sys.stderr)
        return int(getattr(exc, "exit_code", EXIT_ERROR) or EXIT_ERROR)
    except EccError as exc:
        _emit_boundary_error(exc.to_ecos_error(), want_json=want_json)
        return exc.exit_code
    except StepDiagnosticError as exc:
        raw_conf = exc.error.confidence
        conf: Literal["confirmed", "likely", "unknown"] = (
            "likely"
            if raw_conf == "likely"
            else ("unknown" if raw_conf == "unknown" else "confirmed")
        )
        diag = build_diagnostic_record(
            code=exc.error.code,
            summary=exc.error.message,
            scope="step",
            confidence=conf,
            substage=exc.error.substage or None,
            facts=exc.error.facts,
            actions=exc.error.actions,
            termination_refs=list(exc.error.termination_refs),
        )
        env = build_ecos_error(
            code="operation.compilation_failed",
            message=exc.error.message,
            category=diag["category"],
            retryable=False,
            retry_mode="with_changes",
            diagnostic=diag,
        )
        _emit_boundary_error(env, want_json=want_json)
        return EXIT_ERROR
    except KeyboardInterrupt:
        env = build_ecos_error(
            code="operation.cancelled",
            message="Command interrupted by user (SIGINT).",
            category="validation",
            retryable=False,
            retry_mode="never",
        )
        _emit_boundary_error(env, want_json=want_json)
        return 130
    except Exception as exc:
        env = build_ecos_error(
            code="engine.unhandled_exception",
            message=f"{type(exc).__name__}: {exc}",
            category="engine_internal",
            retryable=False,
            retry_mode="never",
        )
        _emit_boundary_error(env, want_json=want_json)
        return EXIT_ERROR
