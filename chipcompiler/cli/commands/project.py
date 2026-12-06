from typing import Annotated

import typer

from chipcompiler.cli.command_handlers import inspect as inspect_handlers
from chipcompiler.cli.command_handlers import project as project_handlers
from chipcompiler.cli.core.apps import create_app
from chipcompiler.cli.core.completion import complete_flow_step
from chipcompiler.cli.core.inputs import (
    CheckInput,
    ConfigInput,
    InitInput,
    LogInput,
    RtlImportInput,
    RunInput,
    StatusInput,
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
    WorkspaceOption,
)
from chipcompiler.cli.inspection.event_view import LEVELS
from chipcompiler.cli.inspection.log_view import DEFAULT_ERROR_LINES

_ROUTABILITY_ONLY_SKIP_STEPS = (
    "preplace",
    "diff_opt",
    "diff_sizing",
    "timing_optimization",
)
_ROUTABILITY_ONLY_PARAM_SETS = (
    "placement:place.timing_opt_enabled=0",
    "placement:place.diff_timing_driven_placement=0",
    "placement:place.differentiable_timing_obj=0",
    "placement:place.with_sta=0",
    "placement:place.timing_eval_flag=0",
    "placement:place.enable_net_weighting=0",
    "placement:place.pin2pin_net_weighting=0",
    "placement:place.detailed_place_flag=0",
)


def register_project_commands(app: typer.Typer) -> None:
    app.command("init", help="Create a new ECC project")(init_cmd)
    app.add_typer(rtl_app, name="rtl")
    app.command("check", help="Validate the current project setup")(check_cmd)
    app.command("run")(run_cmd)
    app.command(
        "status", help="Show a quick run/step progress summary (full evidence: 'ecc report step')"
    )(status_cmd)
    app.command("log", help="Show available logs or step log content")(log_cmd)
    app.command("config")(config_cmd)


rtl_app = create_app(help="Import project RTL sources")


@rtl_app.command("import")
def rtl_import_cmd(
    *,
    filelist: Annotated[str | None, typer.Option("--filelist")] = None,
    verilog: Annotated[list[str] | None, typer.Option("--verilog")] = None,
    from_fe: Annotated[
        str | None,
        typer.Option("--from-fe", help="Import the design of an ecc-fe handoff manifest"),
    ] = None,
    project: ProjectOption = None,
    force: Annotated[bool, typer.Option("--force")] = False,
    plain: PlainOption = False,
) -> None:
    if from_fe and (filelist or verilog):
        raise typer.BadParameter("--from-fe cannot be combined with --filelist or --verilog")
    if not from_fe and not filelist and not verilog:
        raise typer.BadParameter("provide --filelist, --from-fe or at least one --verilog")
    command_input = RtlImportInput(
        output=output_options(plain=plain),
        project=project_options(project),
        filelist=filelist,
        verilog=tuple(verilog or ()),
        from_fe=from_fe,
        force=force,
    )
    execute_command("project", command_input, project_handlers.import_rtl)


def init_cmd(
    *,
    name: Annotated[str, typer.Argument()],
    example: Annotated[str | None, typer.Option("--example", help="Bundled example: gcd")] = None,
    project_name: Annotated[str | None, typer.Option("--project-name")] = None,
    design_name: Annotated[str | None, typer.Option("--design-name")] = None,
    mpc_resource_id: Annotated[str | None, typer.Option("--mpc-resource-id")] = None,
    mpc_display_name: Annotated[str | None, typer.Option("--mpc-display-name")] = None,
    mpc_version: Annotated[str | None, typer.Option("--mpc-version")] = None,
    mpc_root: Annotated[str | None, typer.Option("--mpc-root")] = None,
    mpc_design_index: Annotated[int | None, typer.Option("--mpc-design-index", min=0)] = None,
    mpc_contract_version: Annotated[str | None, typer.Option("--mpc-contract-version")] = None,
    mpc_interface: Annotated[str | None, typer.Option("--mpc-interface")] = None,
    mpc_uid: Annotated[str | None, typer.Option("--mpc-uid")] = None,
    mpc_cell: Annotated[str | None, typer.Option("--mpc-cell")] = None,
    mpc_macro_json: Annotated[str | None, typer.Option("--mpc-macro-json")] = None,
    plain: PlainOption = False,
) -> None:
    command_input = InitInput(
        name=name,
        output=output_options(plain=plain),
        project_name=project_name,
        design_name=design_name,
        example=example,
        mpc_resource_id=mpc_resource_id,
        mpc_display_name=mpc_display_name,
        mpc_version=mpc_version,
        mpc_root=mpc_root,
        mpc_design_index=mpc_design_index,
        mpc_contract_version=mpc_contract_version,
        mpc_interface=mpc_interface,
        mpc_uid=mpc_uid,
        mpc_cell=mpc_cell,
        mpc_macro_json=mpc_macro_json,
    )
    execute_command("init", command_input, project_handlers.init)


def check_cmd(
    *,
    project: ProjectOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
    workspace: WorkspaceOption = None,
) -> None:
    command_input = CheckInput(
        output=output_options(plain=plain, json_output=json_output),
        project=project_options(project),
        workspace=workspace,
    )
    execute_command("check", command_input, project_handlers.check)


def run_cmd(
    *,
    project: ProjectOption = None,
    overwrite: Annotated[bool, typer.Option("--overwrite")] = False,
    workspace: Annotated[
        str | None,
        typer.Option(
            "--workspace",
            help="Create, select, or resume a workspace name or absolute path",
        ),
    ] = None,
    resume: Annotated[
        bool,
        typer.Option("--resume", help="Continue from the first non-successful step"),
    ] = False,
    from_step: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="Re-execute a step and its persisted suffix",
            autocompletion=complete_flow_step,
        ),
    ] = None,
    to_step: Annotated[
        str | None,
        typer.Option(
            "--to",
            help="Inclusive final step for --from or --resume",
            autocompletion=complete_flow_step,
        ),
    ] = None,
    only: Annotated[
        str | None,
        typer.Option(
            "--only",
            help="Run exactly one persisted step",
            autocompletion=complete_flow_step,
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Re-execute an already successful --only step"),
    ] = False,
    preset: Annotated[
        str | None,
        typer.Option(
            "--preset",
            help="Flow preset for this run only, e.g. --preset syn_sta (does not edit ecc.toml)",
        ),
    ] = None,
    routability_only: Annotated[
        bool,
        typer.Option(
            "--routability-only",
            help="Skip timing-driven backend steps and run DreamPlace in FastEGR "
            "routability-only mode (no detailed placement)",
        ),
    ] = False,
    param_set: Annotated[
        list[str] | None,
        typer.Option(
            "--set",
            help="Set parameter override (repeatable, e.g. --set place.target_density=0.65)",
        ),
    ] = None,
    expected_revision: ExpectedRevisionOption = None,
    command_id: CommandIdOption = "",
    no_wait: NoWaitOption = False,
    run_id: Annotated[str, typer.Option("--run-id")] = "",
    runtime_id: Annotated[str, typer.Option("--runtime-id")] = "",
    log_file: Annotated[str, typer.Option("--log-file")] = "",
    plain: PlainOption = False,
    json_output: JsonOption = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Terminal progress also shows each finished stage of a step and, "
            "for a failed step, the step-log lines around the error",
        ),
    ] = False,
) -> None:
    """Run the configured RTL-to-GDS flow.

    `--set KEY=VALUE` applies a one-off parameter override; it is accepted
    only when the run creates a workspace (including `--overwrite`) and is
    recorded in `home/cli-param-overrides.json`. On an existing workspace it
    fails with `set_requires_fresh_run`. Use
    `ecc param set KEY VALUE --workspace NAME` instead. Precedence:
    `--set` > `ecc.toml` `[params]` > defaults.

    Parameterized fields in `config/*.json` are re-refreshed from
    `home/params.toml` and the PDK before every step, so manual edits are
    overwritten. Each step reads the previous step's `output/`; the first
    step reads the design's origin verilog/DEF.

    A failed run reports the failed step, `failure_kind`, a one-line `reason`
    and `reason_log` (the step-log line it comes from); `--json` adds the
    whole failure record. A run with a run id writes its event log to
    `log/<run_id>.events.jsonl` in the workspace (field `events`).

    See 'ecc doc config' for the full reference.
    """
    command_input = RunInput(
        output=output_options(plain=plain, json_output=json_output, verbose=verbose),
        project=project_options(project),
        overwrite=overwrite,
        skip=_ROUTABILITY_ONLY_SKIP_STEPS if routability_only else (),
        param_set=(
            (*_ROUTABILITY_ONLY_PARAM_SETS, *(param_set or ()))
            if routability_only
            else tuple(param_set or ())
        ),
        workspace=workspace,
        resume=resume,
        from_step=from_step,
        to_step=to_step,
        only=only,
        force=force,
        preset=preset,
        expected_revision=expected_revision,
        command_id=command_id,
        no_wait=no_wait,
        run_id=run_id,
        runtime_id=runtime_id,
        log_file=log_file,
    )
    execute_command("run", command_input, project_handlers.run)


def status_cmd(
    *,
    project: ProjectOption = None,
    plain: PlainOption = False,
    workspace: WorkspaceOption = None,
    json_output: JsonOption = False,
) -> None:
    command_input = StatusInput(
        output=output_options(plain=plain, json_output=json_output),
        project=project_options(project),
        workspace=workspace,
    )
    execute_command("status", command_input, inspect_handlers.status, read_only=True)


def log_cmd(
    *,
    step: Annotated[str | None, typer.Argument()] = None,
    project: ProjectOption = None,
    plain: PlainOption = False,
    json_output: JsonOption = False,
    workspace: WorkspaceOption = None,
    errors: Annotated[
        bool,
        typer.Option(
            "--errors",
            help="Only the error, crash and warning lines of STEP's log, with their line "
            f"numbers (the last {DEFAULT_ERROR_LINES} unless --limit); for a failed step, "
            "first the reason ECC recorded",
        ),
    ] = False,
    events: Annotated[
        bool,
        typer.Option("--events", help="The run event log; with STEP, that step's events only"),
    ] = False,
    run_id: Annotated[
        str | None, typer.Option("--run-id", help="--events of this run (default: the latest)")
    ] = None,
    event_type: Annotated[
        str | None,
        typer.Option(
            "--type", help="--events of these types, comma-separated (e.g. step.finished)"
        ),
    ] = None,
    level: Annotated[
        str | None,
        typer.Option("--level", help="--events at or above this level: info, warning, error"),
    ] = None,
    limit: Annotated[
        int | None, typer.Option("--limit", min=1, help="Keep the last N lines or events")
    ] = None,
) -> None:
    """Show available logs, a step log, its error lines, or the run event log."""
    if errors and events:
        raise typer.BadParameter("--errors and --events cannot be used together")
    if errors and step is None:
        raise typer.BadParameter("--errors reads one step log: name the step")
    if not events and (run_id or event_type or level):
        raise typer.BadParameter("--run-id, --type and --level select --events")
    if level is not None and level not in LEVELS:
        raise typer.BadParameter(f"--level must be one of: {', '.join(LEVELS)}")
    command_input = LogInput(
        output=output_options(plain=plain, json_output=json_output),
        project=project_options(project),
        step=step,
        workspace=workspace,
        errors=errors,
        events=events,
        run_id=run_id,
        types=tuple(part.strip() for part in (event_type or "").split(",") if part.strip()),
        level=level,
        limit=limit,
    )
    execute_command("log", command_input, inspect_handlers.log)


def config_cmd(
    *,
    step: Annotated[str | None, typer.Argument()] = None,
    project: ProjectOption = None,
    plain: PlainOption = False,
    workspace: WorkspaceOption = None,
    json_output: JsonOption = False,
) -> None:
    """Show resolved project or step configuration.

    Without STEP: resolved project-level configuration. With STEP: the
    configuration files actually in effect for that step. Inserted LEC
    checks (`lec@<step>`), `lvs`, `post_route_lec`, and `harden` have no
    step-specific configuration (Tcl-driven, tool-default, or reusing
    `db_ecc.json`).

    See 'ecc doc config' for the full reference.
    """
    command_input = ConfigInput(
        output=output_options(plain=plain, json_output=json_output),
        project=project_options(project),
        step=step,
        workspace=workspace,
    )
    execute_command("config", command_input, inspect_handlers.config)
