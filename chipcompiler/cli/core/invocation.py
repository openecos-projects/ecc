import copy
import os
import sys
from collections.abc import Callable
from contextlib import nullcontext
from typing import TypeVar

import typer

from chipcompiler.cli.core.inputs import (
    CheckInput,
    InitInput,
    MacroImportInput,
    MacroRemoveInput,
    MacroSetInput,
    MacroShowInput,
    ParamApplyInput,
    ParamDiffInput,
    ParamEditInput,
    ParamListInput,
    ParamSetInput,
    ParamShowInput,
    ParamUnsetInput,
    ProjectOptions,
    RunInput,
    WorkspaceCreateInput,
    WorkspaceImportInput,
    WorkspaceReconcileDeletesInput,
)
from chipcompiler.cli.core.inputs import CommandInput as CommandInput
from chipcompiler.cli.core.types import CommandContext, CommandResult, OutputMode
from chipcompiler.cli.project.config import (
    ConfigUnreadableError,
    load_run_config,
    resolve_project_dir,
)

_DUAL_SCOPE_INPUTS = (
    ParamListInput,
    ParamShowInput,
    ParamSetInput,
    ParamUnsetInput,
    ParamDiffInput,
    ParamApplyInput,
    ParamEditInput,
    MacroSetInput,
    MacroRemoveInput,
    MacroImportInput,
    MacroShowInput,
)


CommandInputT = TypeVar("CommandInputT", bound=CommandInput)
CommandHandler = Callable[[CommandInputT, CommandContext], CommandResult]


def output_mode(*, plain: bool, json_output: bool = False) -> OutputMode:
    if plain and json_output:
        raise typer.BadParameter("--plain and --json cannot be used together")
    if json_output:
        return OutputMode.JSON
    if plain:
        return OutputMode.PLAIN
    return OutputMode.TEXT


def _resolve_manifest_workspace(
    project_dir: str,
    workspace_name: str | None,
    *,
    allow_create: bool,
    allow_bare_project: bool = False,
    workspace_path: str | None = None,
    path_selector: bool = False,
    blocking: bool = True,
) -> tuple[str, str | None, str | None]:
    """Resolve a managed workspace from a project.json manifest.

    Returns (workspace_dir, workspace_id, error). A run may name a new
    single-segment workspace or select an absolute path; read-only commands
    may only select declarations. ``allow_bare_project`` is for a command
    that also works on the project itself: with no selector and no active
    workspace it gets no workspace id instead of a selection error.
    """
    from chipcompiler.cli.project.run_prepare import (
        invalid_workspace_name,
        invalid_workspace_selection,
    )
    from chipcompiler.project.records.manifest import load_manifest

    manifest = (
        load_manifest(project_dir) if blocking else load_manifest(project_dir, blocking=False)
    )
    active = manifest.active_workspaces()

    if path_selector and workspace_path is not None:
        canonical_path = os.path.realpath(workspace_path)
        path_match = next(
            (
                workspace
                for workspace in manifest.workspaces
                if os.path.realpath(workspace.workspace_path) == canonical_path
            ),
            None,
        )
        if path_match is not None:
            return path_match.workspace_path, path_match.workspace_id, None

    if workspace_name is None:
        if len(active) == 1:
            return active[0].workspace_path, active[0].workspace_id, None
        ids = ", ".join(w.workspace_id for w in active) or "(none)"
        if allow_create and not active:
            return os.path.join(project_dir, "default"), "default", None
        if allow_bare_project and not active:
            return os.path.join(project_dir, "default"), None, None
        return (
            os.path.join(project_dir, "default"),
            None,
            f"workspace_required: --workspace is required; declared workspaces: {ids}",
        )

    if invalid_workspace_name(workspace_name):
        return (
            os.path.join(project_dir, "default"),
            None,
            invalid_workspace_selection(workspace_name),
        )

    match = manifest.find_workspace(workspace_name)
    if match is not None:
        if workspace_path is not None and os.path.realpath(match.workspace_path) != workspace_path:
            return (
                match.workspace_path,
                match.workspace_id,
                f"workspace_id_conflict: workspace {workspace_name!r} is already declared at "
                f"{match.workspace_path}",
            )
        return match.workspace_path, match.workspace_id, None
    ids = ", ".join(w.workspace_id for w in active) or "(none)"
    if allow_create:
        target = workspace_path or os.path.join(project_dir, workspace_name)
        if workspace_path is not None:
            for workspace in manifest.workspaces:
                if os.path.realpath(workspace.workspace_path) == os.path.realpath(target):
                    return (
                        target,
                        workspace_name,
                        f"workspace_path_conflict: path is already declared as "
                        f"{workspace.workspace_id!r}",
                    )
        from chipcompiler.cli.project.workspace_location import (
            WorkspacePathError,
            validate_new_workspace_location,
        )

        try:
            validate_new_workspace_location(
                target, project_dir, (workspace.workspace_path for workspace in manifest.workspaces)
            )
        except WorkspacePathError as exc:
            return target, workspace_name, f"{exc.code}: {exc}"
        return target, workspace_name, None
    return (
        os.path.join(project_dir, workspace_name),
        workspace_name,
        f"workspace_not_declared: unknown workspace {workspace_name!r}; declared workspaces: {ids}",
    )


def build_context(command_input: CommandInput) -> CommandContext:
    command_input = apply_location_defaults(command_input)
    project = command_input.project.project
    project_dir = resolve_project_dir(project)
    run_dir = os.path.join(project_dir, "default")
    run_id: str | None = None

    workspace_name = getattr(command_input, "workspace", None)
    workspace_path_selector = False
    supplied_workspace_path = (
        command_input.path
        if isinstance(command_input, (WorkspaceCreateInput, WorkspaceImportInput))
        else None
    )
    blocking = not bool(getattr(command_input, "no_wait", False))
    workspace_path = None
    workspace_path_explicit = False
    config_error = None
    try:
        cfg = (
            load_run_config(project_dir)
            if blocking
            else load_run_config(project_dir, blocking=False)
        )
    except ConfigUnreadableError as exc:
        cfg = None
        config_error = str(exc)

    from chipcompiler.project.records.manifest import (
        ManifestError,
        classify_project,
        load_manifest,
    )

    project_state = classify_project(project_dir)
    manifest_error = None

    # ``ecc run`` and workspace-consuming read-only commands accept an
    # absolute path directly as the workspace selector. The explicit import
    # command keeps its separate NAME + --path contract so callers can choose
    # an ID that differs from the directory basename.
    if (
        workspace_name is not None
        and os.path.isabs(workspace_name)
        and not isinstance(command_input, WorkspaceImportInput)
    ):
        supplied_workspace_path = workspace_name
        workspace_path_selector = True
        workspace_path_explicit = True

    if supplied_workspace_path is not None and workspace_name is None:
        run_dir, run_id = os.path.join(project_dir, "default"), None
        manifest_error = "path_requires_workspace: --path requires --workspace"
        project_state = "invalid_workspace"
    elif supplied_workspace_path is not None:
        from chipcompiler.cli.project.workspace_location import (
            WorkspacePathError,
            canonical_explicit_workspace_path,
        )

        try:
            workspace_path = canonical_explicit_workspace_path(supplied_workspace_path, project_dir)
            if workspace_path_selector:
                workspace_name = os.path.basename(workspace_path)
                if not workspace_name:
                    run_dir, run_id = os.path.join(project_dir, "default"), None
                    manifest_error = (
                        "workspace_path_invalid_id: workspace path must end in a named directory"
                    )
                    project_state = "invalid_workspace"
        except WorkspacePathError as exc:
            run_dir, run_id = os.path.join(project_dir, "default"), workspace_name
            manifest_error = f"{exc.code}: {exc}"
            project_state = "invalid_workspace"

    if project_state != "invalid_workspace" and workspace_name is not None:
        from chipcompiler.cli.project.run_prepare import (
            invalid_workspace_name,
            invalid_workspace_selection,
        )

        if invalid_workspace_name(workspace_name):
            run_dir, run_id = os.path.join(project_dir, "default"), None
            manifest_error = invalid_workspace_selection(workspace_name)
            project_state = "invalid_workspace"
        else:
            run_dir, run_id = (
                workspace_path or os.path.join(project_dir, workspace_name),
                workspace_name,
            )
    elif project_state != "invalid_workspace":
        run_dir, run_id = os.path.join(project_dir, "default"), None

    if project_state == "manifest":
        # Manifest projects use the manifest workspaces table for discovery
        # even when an ecc.toml also exists (config values still layer the
        # ecc.toml above the manifest base).
        try:
            if isinstance(command_input, WorkspaceReconcileDeletesInput):
                if blocking:
                    load_manifest(project_dir)
                else:
                    load_manifest(project_dir, blocking=False)
            else:
                run_dir, run_id, manifest_error = _resolve_manifest_workspace(
                    project_dir,
                    workspace_name,
                    allow_create=isinstance(
                        command_input, (RunInput, WorkspaceCreateInput, WorkspaceImportInput)
                    ),
                    # `ecc check` runs before the first workspace exists
                    # (`ecc init` hints it): it then validates the project.
                    allow_bare_project=isinstance(command_input, CheckInput),
                    workspace_path=workspace_path,
                    path_selector=workspace_path_selector,
                    blocking=blocking,
                )
        except ManifestError as exc:
            run_dir, run_id = os.path.join(project_dir, "default"), workspace_name
            manifest_error = f"manifest_invalid: {exc}"
    elif project_state != "invalid_workspace":
        workspace_id = workspace_name or "default"
        run_dir, run_id = workspace_path or os.path.join(project_dir, workspace_id), workspace_id
        if (
            isinstance(command_input, (RunInput, WorkspaceCreateInput, WorkspaceImportInput))
            and cfg is not None
            and config_error is None
        ):
            from chipcompiler.cli.project.workspace_location import (
                WorkspacePathError,
                validate_new_workspace_location,
            )

            try:
                validate_new_workspace_location(run_dir, project_dir)
            except WorkspacePathError as exc:
                manifest_error = f"{exc.code}: {exc}"
                project_state = "invalid_workspace"

    mode = output_mode(
        plain=command_input.output.plain,
        json_output=command_input.output.json,
    )

    return CommandContext(
        project_dir=project_dir,
        project=project,
        run_dir=run_dir,
        run_id=run_id,
        output_mode=mode,
        verbose=command_input.output.verbose,
        config_error=config_error,
        config=cfg,
        project_state=project_state,
        manifest_error=manifest_error,
        workspace_path_explicit=workspace_path_explicit,
        no_wait=not blocking,
    )


def apply_location_defaults(command_input: CommandInputT) -> CommandInputT:
    if isinstance(command_input, InitInput):
        return command_input
    from chipcompiler.cli.project.current_location import resolve_current_location

    workspace_supported = hasattr(command_input, "workspace")
    workspace = getattr(command_input, "workspace", None)
    project = command_input.project.project
    # Explicit --project without --workspace selects project scope for dual-scope commands.
    infer_workspace = workspace_supported and not (
        project is not None and workspace is None and isinstance(command_input, _DUAL_SCOPE_INPUTS)
    )
    blocking = not bool(getattr(command_input, "no_wait", False))
    location = resolve_current_location(
        project, workspace, workspace_supported=infer_workspace, blocking=blocking
    )
    changes: dict[str, object] = {}
    if location.project != project:
        changes["project"] = ProjectOptions(project=location.project)
    if workspace_supported and location.workspace != workspace:
        changes["workspace"] = location.workspace
    if not changes:
        return command_input
    updated = copy.copy(command_input)
    for name, value in changes.items():
        object.__setattr__(updated, name, value)
    return updated


def _should_colorize():
    from chipcompiler.cli.rendering.pretty import supports_color

    return supports_color(file=sys.stdout)


def workspace_schema_failure(ctx: CommandContext) -> CommandResult | None:
    """Reject incompatible workspace schemas before opening a workspace."""
    from pathlib import Path

    from chipcompiler.cli.core.exit_codes import EXIT_CONTRACT_INCOMPATIBLE
    from chipcompiler.cli.core.records import legacy_workspace_error_record
    from chipcompiler.storage.schema import probe_workspace_schema_readonly

    probe = probe_workspace_schema_readonly(
        Path(ctx.project_dir), Path(ctx.run_dir) if ctx.run_dir else None
    )
    if probe.compatible:
        return None
    record = legacy_workspace_error_record()
    if probe.reason:
        record["message"] = probe.reason
    record["code"] = "contract.workspace_schema_incompatible"
    return CommandResult.err([record], exit_code=EXIT_CONTRACT_INCOMPATIBLE)


def _legacy_workspace_result(command: str, ctx: CommandContext) -> CommandResult | None:
    # Status checks the schema after resolving its manifest entry. An archived
    # workspace can still report runtime state when its ledger is unreadable.
    if command in ("run", "check", "edit", "param", "macro", "flow") and (
        failure := workspace_schema_failure(ctx)
    ):
        return failure
    if command not in ("run", "check", "status") or ctx.project_state != "legacy":
        return None
    from chipcompiler.cli.core.exit_codes import EXIT_CONTRACT_INCOMPATIBLE
    from chipcompiler.cli.core.records import legacy_workspace_error_record

    return CommandResult.err(
        [legacy_workspace_error_record()], exit_code=EXIT_CONTRACT_INCOMPATIBLE
    )


def _busy_error_code(command: str, render_key: str | None, command_input: CommandInput) -> str:
    if render_key in ("project:apply", "project:set", "project:unset"):
        return "project_busy"
    if command == "param" and getattr(command_input, "workspace", None) is None:
        return "project_busy"
    return "workspace_busy"


def execute_command(
    command: str,
    command_input: CommandInputT,
    handler: CommandHandler[CommandInputT],
    render_key: str | None = None,
    *,
    read_only: bool = False,
) -> None:
    from chipcompiler.cli.core.records import error_record
    from chipcompiler.cli.rendering.renderers import render_command_result
    from chipcompiler.project.records.import_journal import read_without_recovery

    color = _should_colorize()
    selected_render_key = render_key or command
    try:
        with read_without_recovery() if read_only else nullcontext():
            command_input = apply_location_defaults(command_input)
            ctx = build_context(command_input)
            result = _legacy_workspace_result(command, ctx)
            if result is None:
                result = handler(command_input, ctx)
    except BlockingIOError:
        mode = output_mode(
            plain=command_input.output.plain,
            json_output=command_input.output.json,
        )
        busy_ctx = CommandContext(
            project_dir=resolve_project_dir(command_input.project.project),
            project=command_input.project.project,
            run_dir="",
            run_id=None,
            output_mode=mode,
            no_wait=bool(getattr(command_input, "no_wait", False)),
        )
        busy_result = CommandResult.err(
            [error_record(_busy_error_code(command, render_key, command_input))],
            exit_code=20,
        )
        render_command_result(
            command, selected_render_key, busy_result, busy_ctx, command_input, color=color
        )
        raise typer.Exit(code=busy_result.exit_code) from None

    render_command_result(command, selected_render_key, result, ctx, command_input, color=color)

    raise typer.Exit(code=result.exit_code)
