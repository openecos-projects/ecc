"""Managed workspace declarations and lifecycle commands."""

import os
import shlex
import shutil

from chipcompiler.cli.core.inputs import WorkspaceImportInput, WorkspaceListInput
from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.records import error_record, manifest_error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.project.records.manifest import (
    CONFIG_FILENAME,
    ManifestError,
    find_manifest,
    load_manifest,
)


def list_workspaces(_command_input: WorkspaceListInput, ctx: CommandContext) -> CommandResult:
    if find_manifest(ctx.project_dir) is None:
        return CommandResult.err(
            [error_record("manifest_required", reason="No project.json", path=ctx.project_dir)]
        )
    try:
        manifest = load_manifest(ctx.project_dir)
    except ManifestError as exc:
        return CommandResult.err([error_record("manifest_invalid", reason=str(exc))])

    from chipcompiler.cli.inspection.runtime import runtime_fields
    from chipcompiler.project.workspace_state import project_workspace_state

    active = manifest.active_workspaces()
    default = active[0] if len(active) == 1 else None
    records = []
    for entry in manifest.workspaces:
        state = project_workspace_state(manifest, entry)
        records.append(
            {
                "workspace_id": entry.workspace_id,
                "status": state.status,
                "archived": state.archived,
                "flow_state": state.flow_state,
                "run_state": state.run_state,
                "path": entry.workspace_path,
                "active": not state.archived,
                "default": entry is default,
                **runtime_fields(state, manifest.project_dir),
            }
        )
    return CommandResult.ok(records)


def refresh_workspace(command_input, ctx: CommandContext) -> CommandResult:
    """Recreate one managed workspace from current project configuration."""
    if ctx.project_state != "manifest":
        return CommandResult.err(
            [
                error_record(
                    "workspace_refresh_requires_managed_workspace",
                    reason="refresh requires a workspace declared in project.json",
                )
            ]
        )
    if ctx.manifest_error:
        # An undeclared name still resolves run_dir to <project>/<name>.
        # Refreshing it would rebuild a directory the project does not manage.
        return CommandResult.err(
            [error_record(ctx.manifest_error.split(":", 1)[0], reason=ctx.manifest_error)]
        )
    if not os.path.isdir(ctx.run_dir):
        return _workspace_directory_missing(ctx)
    from chipcompiler.cli.project.workspace_location import workspace_replacement_error
    from chipcompiler.data.workspace.config_manifest import modified_derived_configs

    problem = workspace_replacement_error(ctx.project_dir, ctx.run_dir)
    if problem is not None:
        return CommandResult.err([error_record("workspace_path_unsafe", reason=problem)])
    modified = modified_derived_configs(ctx.run_dir)
    if modified and not command_input.force:
        return CommandResult.err(
            [
                error_record(
                    "derived_configs_modified",
                    workspace=ctx.run_dir,
                    files=", ".join(modified),
                    reason="config/*.json changed since the last derivation; "
                    "refresh would overwrite those edits",
                    hint="rerun with --force to overwrite, or carry the edits "
                    "through 'ecc param set --workspace' / ecc.toml instead",
                )
            ]
        )
    cfg = ctx.config
    from chipcompiler.cli.command_handlers.project import _config_error_code
    from chipcompiler.cli.project import effective_config

    resolved = effective_config.resolve_effective_config(ctx, ctx.run_id, cfg)
    if isinstance(resolved, CommandResult):
        return resolved
    cfg, flow_config, warnings = resolved
    errors = effective_config.validate_effective(
        ctx,
        cfg,
        fresh=True,
        flow_config=flow_config,
    )
    if errors:
        return CommandResult.err(
            [error_record(_config_error_code(problem), reason=problem) for problem in errors]
        )
    from chipcompiler.cli.project.workspace_spec import workspace_update_spec
    from chipcompiler.engine import update_workspace_from_spec
    from chipcompiler.engine.snapshot.store import (
        read_engineering_snapshot,
        read_engineering_snapshot_from_directory,
    )
    from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
    from chipcompiler.storage.generation.tree import remove_workspace_tree

    backup_directory = None
    fallback_backup = None
    filelist_plan = None
    try:
        current = read_engineering_snapshot_from_directory(ctx.run_dir)
        expected = command_input.expected_revision or current["workspaceRevision"]
        spec, bindings = workspace_update_spec(ctx.run_dir, cfg, flow_config)
        if command_input.step_subprocess is not None:
            spec["flow"]["stepSubprocess"] = command_input.step_subprocess
        # Keep compatibility with older embedders that provide the lifecycle
        # callable without the optional backup keyword. The in-tree engine
        # supports it; this fallback only preserves the previous generation
        # when an older callable is injected.
        import inspect
        from pathlib import Path

        update_parameters = inspect.signature(update_workspace_from_spec).parameters
        supports_backup = "retain_backup" in update_parameters
        if command_input.keep_backup and not supports_backup:
            from shutil import copytree

            from chipcompiler.engine.workspace.backup import _free_backup_path

            fallback_backup = _free_backup_path(Path(ctx.run_dir))
            copytree(ctx.run_dir, fallback_backup)
        update_kwargs = {
            "blocking": not command_input.no_wait,
            **({"retain_backup": command_input.keep_backup} if supports_backup else {}),
        }
        if not command_input.expected_revision and "revision_pinned" in update_parameters:
            # The revision was filled in above, not named by the caller: it
            # is checked, but it is not part of the command's identity.
            update_kwargs["revision_pinned"] = False
        if spec.get("inputMode") == "rtl" and len(cfg.design_rtl) > 1:
            from chipcompiler.project.inputs.filelist import materialize_rtl_filelist

            # Keep the stable project bindings in the command fingerprint, not
            # the temporary path used to freeze these sources and include dirs.
            filelist_plan = materialize_rtl_filelist(cfg)
            update_kwargs["filelist_plan"] = filelist_plan
        workspace = update_workspace_from_spec(
            ctx.run_dir,
            expected,
            spec,
            bindings,
            command_input.command_id,
            **update_kwargs,
        )
        backup_directory = getattr(workspace, "backup_directory", None) or fallback_backup
        workspace = getattr(workspace, "workspace", workspace)
        snapshot = read_engineering_snapshot(workspace)
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except WorkspaceLifecycleError as exc:
        return CommandResult.err(
            [error_record(exc.code, reason=str(exc), **exc.details)],
            exit_code=21 if exc.code == "revision_conflict" else 1,
        )
    except Exception as exc:
        if fallback_backup is not None:
            remove_workspace_tree(fallback_backup, ignore_errors=True)
        return CommandResult.err([error_record("workspace_refresh_failed", reason=str(exc))])
    finally:
        if filelist_plan is not None:
            shutil.rmtree(filelist_plan.path.parent, ignore_errors=True)

    backup_id = None
    # As in refresh recovery, only project-local backups can be archive entries.
    if backup_directory is not None and backup_directory.is_relative_to(
        Path(ctx.project_dir).resolve()
    ):
        from chipcompiler.project.registration.manifest import register_workspace_backup

        try:
            register_workspace_backup(
                ctx.project_dir,
                backup_directory,
                source_workspace_id=ctx.run_id,
            )
            backup_id = backup_directory.name
        except (OSError, ValueError) as exc:
            warnings.append(
                error_record(
                    "manifest_write_back_failed",
                    workspace_id=ctx.run_id,
                    reason=f"replace backup could not be registered in project.json: {exc}",
                )
            )
    from chipcompiler.project.registration.manifest import repoint_generation_pointers

    try:
        if ctx.run_id is not None:
            repoint_generation_pointers(ctx.project_dir, ctx.run_id, backup_id)
    except (OSError, ValueError) as exc:
        warnings.append(
            error_record(
                "manifest_write_back_failed",
                workspace_id=ctx.run_id,
                reason=f"baseline/best pointers could not be updated in project.json: {exc}",
            )
        )
    return CommandResult.ok(
        warnings
        + [
            {
                "workspace_id": ctx.run_id,
                "status": "refreshed",
                "workspace": ctx.run_dir,
                "workspace_revision": snapshot["workspaceRevision"],
                **({"backup": str(backup_directory)} if backup_directory else {}),
            }
        ]
    )


def import_workspace(command_input: WorkspaceImportInput, ctx: CommandContext) -> CommandResult:
    """Register an existing workspace without opening or changing it."""
    if ctx.project_state == "legacy":
        from chipcompiler.cli.core.records import legacy_workspace_error_record

        return CommandResult.err([legacy_workspace_error_record()])
    if ctx.manifest_error:
        return CommandResult.err(
            [
                error_record(
                    ctx.manifest_error.split(":", 1)[0],
                    reason=ctx.manifest_error,
                )
            ]
        )
    cfg = ctx.config
    if cfg is None and ctx.project_state != "manifest":
        return CommandResult.err(
            [
                error_record(
                    "missing_config",
                    path=os.path.join(ctx.project_dir, CONFIG_FILENAME),
                )
            ]
        )

    if ctx.project_state == "manifest":
        from chipcompiler.cli.project import effective_config

        resolved = effective_config.resolve_effective_config(ctx, command_input.workspace, cfg)
        if isinstance(resolved, CommandResult):
            return resolved
        cfg, _flow_config, warnings = resolved
    else:
        warnings = []
    assert cfg is not None

    from chipcompiler.cli.project.config import resolve_pdk_root
    from chipcompiler.project.registration import (
        WorkspaceRegistrationError,
        register_existing_workspace,
    )

    try:
        outcome, metadata = register_existing_workspace(
            ctx.project_dir,
            cfg=cfg,
            pdk_root=resolve_pdk_root(cfg),
            workspace_id=command_input.workspace,
            workspace_path=ctx.run_dir,
            blocking=not command_input.no_wait,
        )
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except WorkspaceRegistrationError as exc:
        return CommandResult.err(
            [
                error_record(
                    exc.code,
                    workspace_id=command_input.workspace,
                    workspace=ctx.run_dir,
                    reason=str(exc),
                )
            ]
        )

    if outcome.startswith("conflict"):
        return CommandResult.err(
            [
                error_record(
                    "workspace_conflict",
                    workspace_id=command_input.workspace,
                    workspace=ctx.run_dir,
                )
            ]
        )
    if outcome not in ("registered", "existing"):
        return CommandResult.err(
            [
                error_record(
                    "workspace_registration_failed",
                    workspace_id=command_input.workspace,
                    workspace=ctx.run_dir,
                )
            ]
        )

    return CommandResult.ok(
        warnings
        + [
            {
                "workspace_id": command_input.workspace,
                "registration": "imported" if outcome == "registered" else "already_registered",
                "status": metadata.status,
                "workspace": ctx.run_dir,
                "run_cmd": disclosure_cmd("ecc run", ctx.project, command_input.workspace),
            }
        ]
    )


def archive_workspace(command_input, ctx: CommandContext) -> CommandResult:
    return _manage_workspace_lifecycle(command_input, ctx, "archive")


def delete_workspace(command_input, ctx: CommandContext) -> CommandResult:
    return _manage_workspace_lifecycle(command_input, ctx, "delete")


def _manage_workspace_lifecycle(
    command_input, ctx: CommandContext, operation: str
) -> CommandResult:
    import uuid

    from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
    from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
    from chipcompiler.engine.workspace.management import (
        archive_managed_workspace,
        delete_managed_workspace,
        unregister_missing_workspace,
    )

    if ctx.project_state != "manifest" or ctx.manifest_error or ctx.run_id is None:
        return CommandResult.err([manifest_error_record(ctx.manifest_error)])
    missing = not os.path.isdir(ctx.run_dir)
    if missing and operation != "delete":
        return _workspace_directory_missing(ctx)
    try:
        if missing:
            # Nothing is left but the registration: there is no revision to
            # check and no directory to keep or remove.
            workspace = unregister_missing_workspace(
                ctx.project_dir, ctx.run_id, blocking=not command_input.no_wait
            )
            return CommandResult.ok(
                [{"workspace_id": ctx.run_id, "status": "deleted", "workspace": str(workspace)}]
            )
        current = read_engineering_snapshot_from_directory(ctx.run_dir)
        expected = command_input.expected_revision or current["workspaceRevision"]
        command_id = command_input.command_id or str(uuid.uuid4())
        lineage_dependents: list[str] = []
        if operation == "archive":
            workspace = archive_managed_workspace(
                ctx.project_dir,
                ctx.run_id,
                expected,
                command_id=command_id,
                blocking=not command_input.no_wait,
            )
        else:
            from chipcompiler.engine.signoff.lineage import find_lineage_dependents

            lineage_dependents = find_lineage_dependents(ctx.project_dir, ctx.run_id)
            workspace = delete_managed_workspace(
                ctx.project_dir,
                ctx.run_id,
                expected,
                command_id=command_id,
                delete_directory=command_input.delete_directory,
                blocking=not command_input.no_wait,
            )
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except WorkspaceLifecycleError as exc:
        return CommandResult.err(
            [error_record(exc.code, reason=str(exc), **exc.details)],
            exit_code=21 if exc.code == "revision_conflict" else 1,
        )
    except Exception as exc:
        return CommandResult.err([error_record(f"workspace_{operation}_failed", reason=str(exc))])
    records: list[dict] = []
    if operation == "delete" and lineage_dependents:
        records.append(
            {
                "kind": "warning",
                "warning": "lineage_dependents_present",
                "workspace_id": ctx.run_id,
                "dependent_workspaces": lineage_dependents,
                "reason": (
                    "Bounded workspace(s) still reference this workspace for upstream signoff "
                    f"lineage: {', '.join(lineage_dependents)}"
                ),
            }
        )
    records.append(
        {"workspace_id": ctx.run_id, "status": f"{operation}d", "workspace": str(workspace)}
    )
    return CommandResult.ok(records)


def _workspace_directory_missing(ctx: CommandContext) -> CommandResult:
    """The error of a command that needs the directory of a declared workspace."""
    project = ctx.project
    workspace_id = ctx.run_id or ""
    return CommandResult.err(
        [
            error_record(
                "workspace_missing",
                reason=f"workspace directory does not exist: {ctx.run_dir}",
                workspace_id=workspace_id,
                delete_cmd=disclosure_cmd(
                    f"ecc workspace delete {shlex.quote(workspace_id)}", project
                ),
                create_cmd=disclosure_cmd(
                    f"ecc workspace create {shlex.quote(workspace_id)}", project
                ),
            )
        ]
    )


def reconcile_workspace_deletes(command_input, ctx: CommandContext) -> CommandResult:
    from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
    from chipcompiler.engine.workspace.management import reconcile_workspace_deletes as reconcile

    if ctx.project_state != "manifest" or ctx.manifest_error:
        return CommandResult.err([error_record("manifest_invalid", reason=ctx.manifest_error)])
    try:
        recovered = reconcile(ctx.project_dir, blocking=not command_input.no_wait)
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except WorkspaceLifecycleError as exc:
        return CommandResult.err([error_record(exc.code, reason=str(exc), **exc.details)])
    except Exception as exc:
        return CommandResult.err(
            [error_record("workspace_delete_reconcile_failed", reason=str(exc))]
        )
    return CommandResult.ok([{"status": "reconciled", "recovered_deletes": list(recovered)}])


def reset_workspace_flow(command_input, ctx: CommandContext) -> CommandResult:
    import uuid

    from chipcompiler.engine.snapshot.store import (
        read_engineering_snapshot,
        read_engineering_snapshot_from_directory,
    )
    from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
    from chipcompiler.engine.workspace.reset import reset_workspace_flow as reset

    if ctx.project_state != "manifest" or ctx.manifest_error or ctx.run_id is None:
        return CommandResult.err([manifest_error_record(ctx.manifest_error)])
    if not os.path.isdir(ctx.run_dir):
        return _workspace_directory_missing(ctx)
    try:
        current = read_engineering_snapshot_from_directory(ctx.run_dir)
        expected = command_input.expected_revision or current["workspaceRevision"]
        workspace = reset(
            ctx.run_dir,
            expected,
            command_id=command_input.command_id or str(uuid.uuid4()),
            blocking=not command_input.no_wait,
            revision_pinned=bool(command_input.expected_revision),
        )
        snapshot = read_engineering_snapshot(workspace)
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except WorkspaceLifecycleError as exc:
        return CommandResult.err(
            [error_record(exc.code, reason=str(exc), **exc.details)],
            exit_code=21 if exc.code == "revision_conflict" else 1,
        )
    except Exception as exc:
        return CommandResult.err([error_record("workspace_reset_failed", reason=str(exc))])
    return CommandResult.ok(
        [
            {
                "workspace_id": ctx.run_id,
                "status": "flow_reset",
                "workspace": ctx.run_dir,
                "workspace_revision": snapshot["workspaceRevision"],
            }
        ]
    )
