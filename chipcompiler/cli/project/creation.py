"""Prepare Workspace creation and dry-run its checks without writing to disk."""

import uuid
from dataclasses import replace
from pathlib import Path

from chipcompiler.cli.core.inputs import RunInput, WorkspaceCreateInput
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.project.preparation import (
    preflight_fresh_setup,
    resolve_run_setup,
    validate_run_setup,
)
from chipcompiler.project.manifest import ManifestError, load_manifest


def build_create_run_input(
    command_input: WorkspaceCreateInput, ctx: CommandContext
) -> RunInput | CommandResult:
    target = Path(ctx.run_dir).expanduser().absolute()
    project = Path(ctx.project_dir).expanduser().resolve()
    if target.parent.resolve() != project:
        return CommandResult.err(
            [
                error_record(
                    "workspace_path_outside_standard_parent",
                    path=str(target),
                    reason="new Workspaces must be direct children of the Project root",
                )
            ]
        )
    return RunInput(
        output=command_input.output,
        project=command_input.project,
        workspace=command_input.workspace,
        from_step=command_input.from_step,
        to_step=command_input.to_step,
        param_set=command_input.param_set,
        command_id=command_input.command_id or str(uuid.uuid4()),
        no_wait=command_input.no_wait,
    )


def dry_run_workspace_creation(
    command_input: WorkspaceCreateInput,
    ctx: CommandContext,
) -> CommandResult:
    """Run the checks of a fresh Workspace creation and return its plan without writing."""
    run_input = build_create_run_input(command_input, ctx)
    if isinstance(run_input, CommandResult):
        return run_input
    if ctx.project_state == "legacy":
        from chipcompiler.cli.core.records import legacy_workspace_error_record

        return CommandResult.err([legacy_workspace_error_record()])
    if ctx.manifest_error:
        return CommandResult.err(
            [error_record(ctx.manifest_error.split(":", 1)[0], reason=ctx.manifest_error)]
        )

    project = Path(ctx.project_dir).resolve()
    target = Path(ctx.run_dir)
    target = target.parent.resolve() / target.name
    run_name = ctx.run_id or target.name
    supplied = project / (command_input.path or command_input.workspace)
    if supplied.is_symlink():
        return CommandResult.err(
            [
                error_record(
                    "run_exists",
                    workspace_id=run_name,
                    workspace=str(supplied),
                    reason=f"Workspace is a symbolic link: {supplied}",
                )
            ]
        )
    if (target / "home" / "flow.json").is_file():
        return CommandResult.err(
            [error_record("workspace_conflict", reason=f"Workspace already exists: {target}")]
        )
    if target.exists() and not (
        ctx.workspace_path_explicit and target.is_dir() and not any(target.iterdir())
    ):
        return CommandResult.err(
            [
                error_record(
                    "run_exists",
                    workspace_id=run_name,
                    workspace=str(target),
                    reason=f"Workspace already exists: {target}",
                )
            ]
        )
    if ctx.project_state == "manifest":
        try:
            manifest = load_manifest(str(project))
        except (ManifestError, OSError) as exc:
            return CommandResult.err([error_record("invalid_manifest", reason=str(exc))])
        if manifest.find_workspace(run_name) is not None:
            return CommandResult.err(
                [
                    error_record(
                        "run_exists",
                        workspace_id=run_name,
                        workspace=str(target),
                        reason=f"Workspace already registered: {run_name}",
                    )
                ]
            )

    ctx = replace(ctx, project_dir=str(project), run_dir=str(target))
    setup = resolve_run_setup(run_input, ctx, execute_flow=False)
    if isinstance(setup, CommandResult):
        return setup
    if not setup.fresh_target:
        return CommandResult.err(
            [
                error_record(
                    "workspace_conflict", reason=f"Workspace already exists: {setup.run_dir}"
                )
            ]
        )
    validation_error = validate_run_setup(setup, ctx)
    if validation_error is not None:
        return validation_error
    preflight, warning_records = preflight_fresh_setup(setup, ctx.project)
    if preflight is not None:
        return preflight
    return _dry_run_record(setup.cfg, setup.flow_config, warning_records)


def _dry_run_record(cfg, flow_config, warning_records: list[dict]) -> CommandResult:
    from chipcompiler.cli.project.config import resolve_max_parallel_steps
    from chipcompiler.cli.project.flow_selection import project_flow_plan

    plan = project_flow_plan(cfg, flow_config)
    return CommandResult.ok(
        [
            {
                "record": "workspace_dry_run",
                "steps": [step.name for step in plan.steps if step.enabled] if plan else [],
                "max_parallel_steps": resolve_max_parallel_steps(cfg),
            },
            *warning_records,
        ]
    )


def create_command_spec(command_input: RunInput, run_name: str) -> dict:
    """The request `workspace create` records under its command id."""
    return {
        "workspace": run_name,
        "from": command_input.from_step,
        "to": command_input.to_step,
        "parameters": list(command_input.param_set),
    }


def repeats_recorded_create(command_input: RunInput, run_dir: str, run_name: str) -> bool:
    """True when this exact `workspace create` request already built the workspace."""
    if not command_input.command_id:
        return False
    from chipcompiler.engine.workspace.lifecycle import (
        WorkspaceLifecycleError,
        command_retry_matches,
        workspace_command_fingerprint,
    )

    fingerprint = workspace_command_fingerprint(
        "create",
        create_command_spec(command_input, run_name),
        None,
        command_input.expected_revision,
    )
    try:
        return command_retry_matches(Path(run_dir), command_input.command_id, fingerprint)
    except (WorkspaceLifecycleError, OSError, ValueError):
        # A reused id with another request, or an unreadable ledger: not a retry.
        return False
