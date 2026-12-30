import contextlib
import os

from chipcompiler.cli.core.inputs import (
    CheckInput,
    InitInput,
    RtlImportInput,
    RunInput,
)
from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.records import error_record, manifest_error_record, warning_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.project.run_preflight import _preflight_environment, _preflight_flow_range
from chipcompiler.project.records.manifest import CONFIG_FILENAME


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
    from chipcompiler.project.config.checks import project_emir_remediation
    from chipcompiler.project.flow.selection import project_flow_plan
    from chipcompiler.project.inputs import validate_entry_inputs

    clock_warnings = declared_clock_warnings(cfg)
    errors = effective_config.validate_effective(
        ctx, cfg, fresh=False, flow_config=entry_flow_config
    )
    if not errors:
        # A manifest can have no target yet. Declared RTL gets per-file records below.
        plan = project_flow_plan(cfg, entry_flow_config)
        enabled = plan.enabled_steps if plan else ()
        if enabled and (enabled[0] != "synthesis" or not cfg.design_rtl):
            errors.extend(validate_entry_inputs(cfg, enabled[0]))
        if problem := project_emir_remediation(enabled, cfg.params_overrides):
            entry_warnings.append(warning_record("emir_technology_missing", reason=problem))
    if not errors:
        # Hold the PDK to what `ecc run` requires of it for this flow target.
        pdk_problem = run_preflight.pdk_problem_for_project(
            cfg, entry_flow_config, warnings=entry_warnings
        )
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
        preset=command_input.preset,
        skip=command_input.skip,
        insert=command_input.insert,
        step_subprocess=command_input.step_subprocess,
        command_id=command_input.command_id or str(uuid.uuid4()),
        no_wait=command_input.no_wait,
    )
    try:
        return _run_project(run_input, ctx, execute_flow=False)
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)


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
        from chipcompiler.cli.project.flow_selection import attach_klayout_signoff
        from chipcompiler.project.flow.manifest import attach_insert_steps, declared_insert_steps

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
        flow_config = attach_klayout_signoff(flow_config, cfg)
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
    if command_input.skip or command_input.insert:
        from chipcompiler.cli.project.flow_selection import cli_step_policy

        try:
            flow_config = cli_step_policy(
                cfg, flow_config, command_input.skip, command_input.insert
            )
        except ValueError as exc:
            return error("flow_policy_invalid", reason=str(exc))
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
            from chipcompiler.rtl2gds import (
                build_flow_range,
                resolve_klayout_signoff,
                resolve_skip_steps,
            )

            build_flow_range(
                command_input.from_step,
                command_input.to_step,
                skip=resolve_skip_steps(
                    policies or None,
                    materials=ProjectNoClockDecisionResolver(cfg).materials(),
                ),
                klayout_signoff=resolve_klayout_signoff(policies or None),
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
    has_ledger = os.path.exists(flow_json)
    fresh_target = not has_ledger or command_input.overwrite
    # `workspace create` (execute_flow=False) never runs a step, so its --from
    # is only ever one half of a creation range, also on an existing target.
    if (
        (fresh_target or not execute_flow)
        and command_input.from_step is not None
        and command_input.to_step is None
    ):
        return run_existing.half_range_error(command_input.from_step, fresh_target=fresh_target)
    # A range can replace an existing workspace. A new range has nothing to overwrite.
    if command_input.overwrite and command_input.from_step is not None and not has_ledger:
        return error("selector_conflict")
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

    # Only managed projects register runtime processes.
    project_dir = ctx.project_dir if ctx.project_state == "manifest" else None
    return run_workspace.execute_workspace_run(
        command_input,
        ctx.run_dir,
        ctx.run_id,
        project_dir=project_dir,
        ctx=ctx,
    )
