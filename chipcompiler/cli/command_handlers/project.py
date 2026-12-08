import contextlib
import os
import shlex

from chipcompiler.cli.core.inputs import (
    CheckInput,
    InitInput,
    RtlImportInput,
    RunInput,
    WorkspaceImportInput,
)
from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.records import error_record, manifest_error_record, warning_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.project.manifest import CONFIG_FILENAME


def init(command_input: InitInput, ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.project.project_init import ProjectInitError, create_project

    try:
        project_dir = create_project(command_input)
    except ProjectInitError as exc:
        return CommandResult.err([error_record(exc.code, reason=str(exc), path=exc.path)])

    project_arg = ctx.project or command_input.name
    return CommandResult.ok(
        [
            {
                "project": command_input.name,
                "status": "created",
                "path": str(project_dir),
                "check": disclosure_cmd("ecc check", project_arg),
                "run": disclosure_cmd("ecc run", project_arg),
            }
        ]
    )


def import_rtl(command_input: RtlImportInput, ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.project.fe_handoff import import_fe_handoff
    from chipcompiler.cli.project.rtl_import import RtlImportError, import_project_rtl

    try:
        if command_input.from_fe:
            records = import_fe_handoff(
                ctx.project_dir, command_input.from_fe, force=command_input.force
            )
        else:
            records = [
                import_project_rtl(
                    ctx.project_dir,
                    filelist=command_input.filelist,
                    verilog=command_input.verilog,
                    force=command_input.force,
                )
            ]
    except RtlImportError as exc:
        return CommandResult.err([error_record(exc.code, reason=str(exc), path=exc.path)])
    return CommandResult.ok(records)


def check(command_input: CheckInput, ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.project import effective_config, run_preflight

    project = ctx.project

    if ctx.manifest_error:
        # Hybrid projects also resolve the run selector through the
        # manifest; an unresolvable selection is an error, not a warning.
        return CommandResult.err(
            [
                manifest_error_record(
                    ctx.manifest_error,
                    inspect=disclosure_cmd("ecc check", project),
                )
            ]
        )

    # Both manifest-only and hybrid projects validate the effective config:
    # manifest fallback applied, entry layer resolved, manifest relaxations
    # honored, every declared RTL source checked.
    cfg = ctx.config
    entry_flow_config: dict | None = None
    entry_warnings: list[dict] = []
    if ctx.project_state == "manifest":
        resolved_cfg = effective_config.resolve_effective_config(ctx, ctx.run_id, cfg)
        if isinstance(resolved_cfg, CommandResult):
            return resolved_cfg
        cfg, entry_flow_config, entry_warnings = resolved_cfg
    elif cfg is None:
        return CommandResult.err(
            [
                error_record(
                    "missing_config",
                    path=os.path.join(ctx.project_dir, CONFIG_FILENAME),
                    inspect=disclosure_cmd("ecc check", project),
                )
            ]
        )

    from chipcompiler.cli.project.timing_inputs import declared_clock_warnings

    clock_warnings = declared_clock_warnings(cfg)
    errors = effective_config.validate_effective(
        ctx, cfg, fresh=False, flow_config=entry_flow_config
    )
    if not errors:
        # Hold the PDK to what `ecc run` requires of it for this flow target.
        pdk_problem = run_preflight.pdk_problem_for_project(cfg, entry_flow_config)
        errors = [pdk_problem] if pdk_problem else []

    if errors:
        return CommandResult.err(
            [
                {
                    "check": "config",
                    "status": "fail",
                    "reason": err,
                    "source": "ecc.toml" if ctx.config is not None else "project.json",
                    "inspect": disclosure_cmd("ecc check", project),
                }
                for err in errors
            ]
            + clock_warnings
        )

    workspace_display = "default"
    if ctx.run_id is not None:
        workspace_display = ctx.run_dir
        if _canonically_inside(ctx.run_dir, ctx.project_dir):
            with contextlib.suppress(ValueError):
                workspace_display = os.path.relpath(
                    os.path.realpath(ctx.run_dir), os.path.realpath(ctx.project_dir)
                )

    records: list[dict[str, object]] = [
        {
            "project": cfg.design_name,
            "status": "checked",
            "config": "ecc.toml" if ctx.config is not None else "project.json",
            "workspace": workspace_display,
            "run": disclosure_cmd("ecc run", project),
            "inspect_cmd": disclosure_cmd("ecc status", project),
        }
    ]
    from chipcompiler.cli.project.config import ProjectNoClockDecisionResolver

    resolver = ProjectNoClockDecisionResolver(cfg)
    decision = resolver.resolve()
    if decision.enabled or resolver.declared:
        # Ordinary clocked projects keep their established record shape. An
        # enabled or explicitly disabled policy is effective configuration,
        # including inference from an absent/blank clock, and is visible here.
        records[0]["no_clock"] = decision.enabled
        records[0]["no_clock_source"] = decision.source
        if decision.enabled and not (cfg.design_clock_port or "").strip():
            # The virtual clock that times a design without one; an invalid
            # frequency is reported where it is used.
            from chipcompiler.data.workspace.sdc import no_clock_budget

            with contextlib.suppress(ValueError):
                frequency, source = no_clock_budget(cfg.design_frequency_mhz)
                records[0]["no_clock_budget_ns"] = 1000.0 / frequency
                records[0]["no_clock_budget_source"] = source

    if cfg.design_rtl:
        # Every declared RTL source must exist and have a usable shape —
        # the same rules `ecc run` enforces on entry inputs, so `ecc check`
        # never passes a project the next run would reject.
        from chipcompiler.cli.project.effective_config import _validate_rtl_source

        rtl_failures: list[dict] = []
        for entry in cfg.design_rtl:
            reasons = _validate_rtl_source(cfg.project_dir, entry)
            if reasons:
                rtl_failures.extend(
                    {
                        "check": "rtl",
                        "status": "fail",
                        "path": entry,
                        "reason": reason,
                        "inspect": disclosure_cmd("ecc check", project),
                    }
                    for reason in reasons
                )
        if rtl_failures:
            return CommandResult.err(rtl_failures)
        records.append(
            {
                "check": "rtl",
                "status": "pass",
                "path": cfg.design_rtl[0],
                "inspect": disclosure_cmd("ecc check", project),
            }
        )

    from chipcompiler.cli.project.flow_selection import selection_warnings

    records.extend(selection_warnings(cfg, entry_flow_config))
    records.extend(clock_warnings)
    records.extend(entry_warnings)
    # A warning, not a failure: a workspace at an absolute path elsewhere can
    # still run the flow of a project whose own directory has a space.
    checked_path = ctx.run_dir if ctx.run_id is not None else ctx.project_dir
    path_problem = run_preflight.whitespace_path_problem(cfg, entry_flow_config, checked_path)
    if path_problem:
        records.append(
            warning_record("workspace_path_whitespace", path=checked_path, reason=path_problem)
        )

    return CommandResult.ok(records)


def _preflight_environment(
    preset: str | None,
    project: str | None,
    flow_config: dict | None = None,
    cfg=None,
) -> CommandResult | None:
    """Fail fast when the tools a fresh flow target needs are missing.

    The probe set comes from the preset's builder output filtered by the
    effective skip policy, so a skipped step's tool is never probed.

    None means ready.
    """
    from chipcompiler.cli.inspection import env_probe
    from chipcompiler.cli.project import run_preflight
    from chipcompiler.rtl2gds import resolve_insert_steps, resolve_lec_engine, resolve_skip_steps

    if preset is None:
        return None
    from chipcompiler.cli.project.config import ProjectNoClockDecisionResolver

    skip = resolve_skip_steps(
        flow_config,
        materials=ProjectNoClockDecisionResolver(cfg).materials(),
    )
    lec_engine = resolve_lec_engine(flow_config)
    insert = resolve_insert_steps(flow_config)
    probes = env_probe.probe_environment(
        env_probe.probe_components_for_preset(
            preset, skip=skip, lec_engine=lec_engine, insert=insert
        )
    )
    from chipcompiler import rtl2gds as rtl2gds_api

    builder = rtl2gds_api.get_flow_builders().get(preset)
    steps = [] if builder is None else builder()
    steps = rtl2gds_api.insert_flow_steps(
        rtl2gds_api.filter_flow_steps(rtl2gds_api.substitute_lec_engine(steps, lec_engine), skip),
        insert,
        lec_engine,
    )
    step_names = [getattr(step, "value", str(step)) for step, _tool, _state in steps]
    resource_issues = run_preflight.pdk_issues_for_config(cfg, step_names)
    return _preflight_failures(probes, project, preset, resource_issues)


def _preflight_flow_range(flow_config: dict, project: str | None, cfg=None) -> CommandResult | None:
    """Fail fast when the tools a fresh flow range needs are missing.

    The selected range already names its tools, so a missing tool is a
    preflight failure before any manifest registration or workspace
    creation — not a discovery made mid-creation. The range is sliced
    from the policy-filtered chain, matching ledger creation.
    """
    from chipcompiler.cli.inspection import env_probe
    from chipcompiler.cli.project import run_preflight
    from chipcompiler.cli.project.config import ProjectNoClockDecisionResolver
    from chipcompiler.rtl2gds import (
        build_flow_range,
        resolve_insert_steps,
        resolve_lec_engine,
        resolve_skip_steps,
    )

    try:
        steps = build_flow_range(
            flow_config["start_step"],
            flow_config["end_step"],
            skip=resolve_skip_steps(
                flow_config,
                materials=ProjectNoClockDecisionResolver(cfg).materials(),
            ),
            lec_engine=resolve_lec_engine(flow_config),
            insert=resolve_insert_steps(flow_config),
        )
    except ValueError:
        # Range spellings are validated where they are declared (CLI ranges
        # during argument handling, manifest ranges at load time); an
        # unresolvable range here degrades to no preflight, never a new
        # failure mode in front of the run.
        return None
    probes = env_probe.probe_environment(env_probe.probe_components_for_steps(steps))
    step_names = [getattr(step, "value", str(step)) for step, _tool, _state in steps]
    resource_issues = run_preflight.pdk_issues_for_config(cfg, step_names)
    return _preflight_failures(probes, project, None, resource_issues)


def _preflight_failures(
    probes, project: str | None, preset: str | None, extra_issues=()
) -> CommandResult | None:
    """Map failed probes to env_not_ready; None means ready."""
    from chipcompiler.cli.inspection import env_probe

    failures = [p for p in probes if p.status == env_probe.FAIL]
    failures.extend(extra_issues)
    if not failures:
        return None

    def field(item, name, default: object = ""):
        return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)

    records = [
        error_record(
            "env_not_ready",
            reason="; ".join(
                f"{field(item, 'component')}: {field(item, 'remediation') or field(item, 'detail')}"
                for item in failures
            ),
            preset=preset,
            doctor=disclosure_cmd("ecc doctor", project),
        )
    ]
    records.extend(
        {
            "component": field(item, "component"),
            "status": field(item, "status", "fail"),
            "required": field(item, "required", default=True),
            "detail": field(item, "detail"),
            "remediation": field(item, "remediation"),
        }
        for item in failures
    )
    return CommandResult.err(records)


def _canonically_inside(path: str, anchor: str) -> bool:
    """Return True when path's canonical resolution is anchor or below it."""
    real_base = os.path.realpath(anchor)
    real = os.path.realpath(path)
    return real == real_base or real.startswith(real_base.rstrip(os.sep) + os.sep)


def run(command_input: RunInput, ctx: CommandContext) -> CommandResult:
    try:
        return _run_project(command_input, ctx, execute_flow=True)
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)


def create_workspace(command_input, ctx: CommandContext) -> CommandResult:
    """Create and register a Workspace without executing its flow."""
    import uuid
    from pathlib import Path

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
    run_input = RunInput(
        output=command_input.output,
        project=command_input.project,
        workspace=command_input.workspace,
        from_step=command_input.from_step,
        to_step=command_input.to_step,
        param_set=command_input.param_set,
        step_subprocess=command_input.step_subprocess,
        command_id=command_input.command_id or str(uuid.uuid4()),
        no_wait=command_input.no_wait,
    )
    try:
        return _run_project(run_input, ctx, execute_flow=False)
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)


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

    backup_directory = None
    fallback_backup = None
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
            import shutil

            shutil.rmtree(fallback_backup, ignore_errors=True)
        return CommandResult.err([error_record("workspace_refresh_failed", reason=str(exc))])

    backup_id = None
    if backup_directory is not None:
        from chipcompiler.project import register_workspace_backup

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
    from chipcompiler.project import repoint_generation_pointers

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
    from chipcompiler.cli.project.workspace_registration import (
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
        if operation == "archive":
            workspace = archive_managed_workspace(
                ctx.project_dir,
                ctx.run_id,
                expected,
                command_id=command_id,
                blocking=not command_input.no_wait,
            )
        else:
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
    return CommandResult.ok(
        [{"workspace_id": ctx.run_id, "status": f"{operation}d", "workspace": str(workspace)}]
    )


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


def _run_project(
    command_input: RunInput, ctx: CommandContext, *, execute_flow: bool
) -> CommandResult:
    def error(kind: str, **fields) -> CommandResult:
        return CommandResult.err([{"kind": "error", "error": kind, **fields}])

    if ctx.project_state == "legacy":
        from chipcompiler.cli.core.records import legacy_workspace_error_record

        return CommandResult.err([legacy_workspace_error_record()])
    if ctx.manifest_error:
        return error(ctx.manifest_error.split(":", 1)[0], reason=ctx.manifest_error)

    from chipcompiler import rtl2gds as rtl2gds_api
    from chipcompiler.cli.project import run_dispatch, run_existing, run_prepare

    if (selector_err := run_existing.selector_error(command_input)) is not None:
        return selector_err

    project = ctx.project
    project_dir = ctx.project_dir

    cfg = ctx.config
    flow_config = None
    layer_warnings: list[dict] = []
    if cfg is None and ctx.project_state != "manifest":
        return CommandResult.err(
            [
                {
                    "kind": "error",
                    "error": "missing_config",
                    "path": os.path.join(project_dir, CONFIG_FILENAME),
                }
            ]
        )

    from chipcompiler.cli.project import effective_config
    from chipcompiler.cli.project.effective_config import flow_config_selects_steps

    if ctx.project_state == "manifest":
        resolved_cfg = effective_config.resolve_effective_config(ctx, ctx.run_id, cfg)
        if isinstance(resolved_cfg, CommandResult):
            return resolved_cfg
        cfg, flow_config, entry_warnings = resolved_cfg
        layer_warnings.extend(entry_warnings)
    else:
        if cfg is None:
            return CommandResult.err([error_record("missing_config")])
        # Virgin projects have no manifest layer; an ecc.toml skip policy
        # still rides on the flow config (policy-only when no range applies).
        from chipcompiler.cli.project.effective_config import (
            _attach_lec_engine,
            _attach_skip_steps,
            attach_project_no_clock,
        )
        from chipcompiler.cli.project.manifest_flow import (
            attach_insert_steps,
            declared_insert_steps,
        )

        skip_steps = (
            (
                list(cfg.flow_skip_steps)
                if isinstance(cfg.flow_skip_steps, list)
                else cfg.flow_skip_steps
            )
            if "flow.skip_steps" in cfg._explicit_keys and cfg.flow_skip_steps is not None
            else None
        )
        flow_config = _attach_skip_steps(flow_config, skip_steps)
        lec_engine = (
            cfg.flow_lec_engine
            if "flow.lec_engine" in cfg._explicit_keys and cfg.flow_lec_engine is not None
            else None
        )
        flow_config = _attach_lec_engine(flow_config, lec_engine)
        flow_config = attach_project_no_clock(flow_config, cfg)
        flow_config = attach_insert_steps(flow_config, declared_insert_steps(cfg))

    if cfg is None:
        return CommandResult.err([error_record("missing_config")])

    flow_builders = rtl2gds_api.get_flow_builders()
    effective_preset = command_input.preset or cfg.flow_preset
    if command_input.preset is not None and effective_preset not in flow_builders:
        return CommandResult.err(
            [
                error_record(
                    "unsupported_preset",
                    preset=command_input.preset,
                    presets=", ".join(sorted(flow_builders)),
                    inspect=disclosure_cmd("ecc config", project),
                )
            ]
        )
    # The resolved skip policy, LEC engine and inserted steps survive every
    # target override below (they come from configuration, never from the
    # target spelling).
    from chipcompiler.data.workspace.config import FLOW_POLICY_KEYS

    policies = (
        {key: flow_config[key] for key in FLOW_POLICY_KEYS if key in flow_config}
        if isinstance(flow_config, dict)
        else {}
    )
    if command_input.preset is not None:
        # The explicit CLI selection takes precedence over a manifest range
        # for this invocation without changing either project config file.
        cfg.flow_preset = effective_preset
        cfg.manifest_driven = False
        flow_config = dict(policies) or None

    if command_input.from_step is not None and command_input.to_step is not None:
        try:
            from chipcompiler.cli.project.config import ProjectNoClockDecisionResolver
            from chipcompiler.rtl2gds import build_flow_range, resolve_skip_steps

            build_flow_range(
                command_input.from_step,
                command_input.to_step,
                skip=resolve_skip_steps(
                    policies or None,
                    materials=ProjectNoClockDecisionResolver(cfg).materials(),
                ),
            )
        except ValueError as exc:
            return error("flow_range_invalid", reason=str(exc))
        flow_config = {
            "start_step": command_input.from_step,
            "end_step": command_input.to_step,
            **policies,
        }

    cli_overrides: dict[str, object] = {}
    raw_sets = command_input.param_set
    if raw_sets:
        from chipcompiler.params import parse_cli_overrides

        cli_overrides, set_errors = parse_cli_overrides(
            list(raw_sets), (cfg.pdk_name if cfg is not None else "") or None
        )
        if set_errors:
            return CommandResult.err(
                [
                    {
                        "kind": "error",
                        "error": "invalid_parameter",
                        "reason": err,
                    }
                    for err in set_errors
                ]
            )
        set_warning = (
            effective_config.cli_divergence_warning(cfg, cli_overrides)
            if ctx.project_state == "manifest"
            else None
        )
        if set_warning is not None:
            layer_warnings.append(set_warning)

    # TODO: Move non-interactive project run preparation/execution into
    # the historical project runner or
    # chipcompiler.engine.project_run.prepare_and_run. Keep CLI ownership limited
    # to input parsing, progress renderer selection, and CommandResult mapping.
    project_state = ctx.project_state
    warning_records: list[dict] = []
    run_dir = ctx.run_dir
    run_name = ctx.run_id or "default"
    workspace_registered = False

    if project_state in ("virgin", "manifest"):
        resolved = run_prepare.resolve_manifest_run_target(command_input, ctx)
        if isinstance(resolved, CommandResult):
            return resolved
        run_dir, run_name, workspace_registered, warning_records = resolved
    warning_records = layer_warnings + warning_records

    flow_json = os.path.join(run_dir, "home", "flow.json")
    fresh_target = not os.path.exists(flow_json) or command_input.overwrite
    # `workspace create` (execute_flow=False) never runs a step, so its --from
    # is only ever one half of a creation range, also on an existing target.
    if (
        (fresh_target or not execute_flow)
        and command_input.from_step is not None
        and command_input.to_step is None
    ):
        return run_existing.half_range_error(command_input.from_step, fresh_target=fresh_target)
    if fresh_target and (command_input.resume or command_input.only is not None):
        return error("selector_requires_workspace")
    if not fresh_target and ctx.project_state == "manifest" and cfg.manifest_driven:
        return run_dispatch.dispatch_project_run(
            command_input,
            ctx,
            cfg,
            run_dir,
            run_name,
            cli_overrides,
            flow_config,
            project_state,
            warning_records,
            workspace_registered=workspace_registered,
            execute_flow=execute_flow,
        )
    from chipcompiler.cli.project.timing_inputs import declared_clock_warnings

    clock_warnings = declared_clock_warnings(cfg) if fresh_target else []
    errors = effective_config.validate_effective(
        ctx,
        cfg,
        # An overwrite wipes and recreates the target, so it validates as a
        # fresh run (a derivable flow target is required) even when the
        # ledger still exists at preflight time.
        fresh=fresh_target,
        flow_config=flow_config,
        cli_overrides=cli_overrides,
        # Existing runs consume their frozen timing inputs, not the project's source file.
        validate_timing_input=fresh_target,
    )
    if errors:
        return CommandResult.err(
            [
                {
                    "kind": "error",
                    "error": _config_error_code(err),
                    "reason": err,
                }
                for err in errors
            ]
            + clock_warnings
        )

    protected = (project_dir, os.path.join(project_dir, "runs"))
    spelled = {os.path.normpath(p) for p in protected}
    canonical = {os.path.realpath(p) for p in protected}
    if os.path.normpath(run_dir) in spelled or os.path.realpath(run_dir) in canonical:
        return CommandResult.err(
            [
                {
                    "kind": "error",
                    "error": "invalid_workspace",
                    "workspace_id": run_name,
                    "workspace": run_dir,
                    "reason": (
                        "workspace name must not resolve to the project or legacy runs container"
                    ),
                }
            ]
        )

    # Fresh targets preflight before any mutation. Named presets probe the
    # tools their builder needs; manifest/CLI flow ranges derive the same
    # probe set from the selected chain, so a missing tool fails fast
    # instead of surfacing mid-creation.
    if fresh_target:
        from chipcompiler.cli.project.run_preflight import whitespace_path_problem

        path_problem = whitespace_path_problem(cfg, flow_config, run_dir)
        if path_problem:
            return CommandResult.err(
                [
                    error_record(
                        "workspace_path_whitespace",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason=path_problem,
                    )
                ]
            )
        if flow_config_selects_steps(flow_config):
            preflight = _preflight_flow_range(flow_config, project, cfg)
        elif effective_preset:
            preflight = _preflight_environment(effective_preset, project, flow_config, cfg)
        else:
            preflight = None
        if preflight is not None:
            return CommandResult(
                records=(*preflight.records, *clock_warnings), exit_code=preflight.exit_code
            )
        from chipcompiler.cli.project.flow_selection import selection_warnings

        warning_records = [*warning_records, *clock_warnings, *selection_warnings(cfg, flow_config)]

    # The selector path executes steps. `workspace create` on an existing
    # target must not reach it: it reports the workspace instead (#393, #442).
    # It also works on declared workspaces only, so an existing directory the
    # manifest does not declare goes through the dispatcher, which registers
    # it first - the same route an absolute workspace path takes.
    undeclared_directory = project_state == "manifest" and not workspace_registered
    if (
        execute_flow
        and not fresh_target
        and not ctx.workspace_path_explicit
        and not undeclared_directory
        and (
            command_input.resume
            or command_input.from_step is not None
            or command_input.only is not None
        )
    ):
        if cli_overrides:
            return run_existing.rejected_run_overrides(run_name, run_dir)
        return _run_workspace(command_input, ctx)

    return run_dispatch.dispatch_project_run(
        command_input,
        ctx,
        cfg,
        run_dir,
        run_name,
        cli_overrides,
        flow_config,
        project_state,
        warning_records,
        workspace_registered=workspace_registered,
        execute_flow=execute_flow,
    )


def _config_error_code(reason: str) -> str:
    for code in ("step_input_missing", "unsupported_flow_run"):
        if reason.startswith(f"{code}:"):
            return code
    return "config_error"


def _run_workspace(command_input: RunInput, ctx: CommandContext) -> CommandResult:
    def error(kind: str, **fields) -> CommandResult:
        return CommandResult.err([{"kind": "error", "error": kind, **fields}])

    selectors = sum(
        (
            command_input.resume,
            command_input.from_step is not None,
            command_input.only is not None,
        )
    )
    if selectors > 1:
        return error("selector_conflict")
    if command_input.force and command_input.only is None:
        return error("force_requires_only")

    from chipcompiler.cli.project import run_workspace

    # Only manifest projects carry a project.json status to write back.
    project_dir = ctx.project_dir if ctx.project_state == "manifest" else None
    return run_workspace.execute_workspace_run(
        command_input,
        ctx.run_dir,
        ctx.run_id,
        project_dir=project_dir,
        ctx=ctx,
    )
