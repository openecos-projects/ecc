#!/usr/bin/env python

"""Existing-workspace run path: reconcile the persisted ledger against the
flow target, then resume or extend under the workspace lock.

Split out of ``run_prepare`` (the 700-line guideline): the fresh-run and
existing-run lifecycles are separate responsibilities, and the reconcile
wiring belongs next to the ledger it owns.
"""

import shlex
from pathlib import Path

from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.types import CommandResult, OutputMode
from chipcompiler.cli.inspection.failure import run_event_fields, run_failure_fields
from chipcompiler.cli.inspection.notices import run_notice_records


def _declared_selection(flow_config) -> dict:
    """The declared step policies a run's flow config carries."""
    if not isinstance(flow_config, dict):
        return {}
    return {
        key: flow_config[key]
        for key in ("skip_steps", "insert_steps", "no_clock", "klayout_signoff")
        if key in flow_config
    }


def _workspace_flow_target(run_dir: str, flow_config, *, resume: bool) -> dict | None:
    """Resume the saved flow, or apply the declared selection to a saved range."""
    from chipcompiler.data.workspace.config import (
        WorkspaceConfigError,
        WorkspaceFlowTargetError,
        load_workspace_config,
    )

    try:
        workspace_flow = load_workspace_config(run_dir)["_flow"]
    except (FileNotFoundError, OSError, WorkspaceConfigError, WorkspaceFlowTargetError):
        return None
    if resume and workspace_flow:
        return workspace_flow
    if "start" not in workspace_flow or "end" not in workspace_flow:
        return None
    return {**workspace_flow, **_declared_selection(flow_config)}


def _diverging_workspace_param_fixes(
    workspace, run_name: str, overrides: dict, project
) -> list[tuple[str, str]]:
    """Copy-pasteable `ecc param set --workspace` commands for the ecc.toml
    [params] keys whose value differs from the workspace's current value.

    Returns (param, fix command) pairs. Best-effort: keys without a
    resolvable workspace target (or whose config cannot be read) are skipped
    — the generic warning still applies.
    """
    import json as _json

    from chipcompiler.params import lookup_schema, workspace_param_value

    fixes = []
    for key, value in sorted(overrides.items()):
        schema = lookup_schema(key)
        if schema is None:
            continue
        try:
            current = workspace_param_value(workspace, schema)
        except (ValueError, OSError):
            continue
        if current == value:
            continue
        rendered = _json.dumps(value) if isinstance(value, (list, dict, bool)) else str(value)
        rendered = shlex.quote(rendered)
        workspace_arg = shlex.quote(run_name)
        fixes.append(
            (
                key,
                disclosure_cmd(
                    f"ecc param set {key} {rendered} --workspace {workspace_arg}",
                    project,
                ),
            )
        )
    return fixes


def rejected_run_overrides(run_name: str, run_dir: str) -> CommandResult:
    """``ecc run --set`` on an existing workspace: overrides belong to a fresh one."""
    from chipcompiler.cli.core.records import error_record

    return CommandResult.err(
        [
            error_record(
                "set_requires_fresh_run",
                workspace_id=run_name,
                workspace=run_dir,
                reason=(
                    "--set applies only to fresh workspaces; use --overwrite or a new --workspace"
                ),
            )
        ]
    )


def half_range_error(from_step: str, *, fresh_target: bool) -> CommandResult:
    """Error for ``--from`` without ``--to`` on a fresh run or ``workspace create``."""
    from chipcompiler.rtl2gds.builder import rtl2gds_step_names

    if fresh_target:
        chain = rtl2gds_step_names()
        if from_step not in chain:
            available = ", ".join(chain)
            return CommandResult.err(
                [
                    {
                        "kind": "error",
                        "error": "unknown_step",
                        "step": from_step,
                        "reason": f"unknown step '{from_step}'; available steps: {available}",
                    }
                ]
            )
    return CommandResult.err([{"kind": "error", "error": "flow_range_requires_pair"}])


def selector_error(command_input) -> CommandResult | None:
    """Validate mutually exclusive CLI run selectors and range-pair rules."""
    if (
        command_input.to_step is not None
        and command_input.from_step is None
        and not command_input.resume
    ):
        return CommandResult.err([{"kind": "error", "error": "flow_range_requires_pair"}])
    if command_input.from_step is not None and command_input.to_step is not None:
        if any(
            (
                command_input.resume,
                command_input.only is not None,
                command_input.force,
                command_input.preset,
                command_input.overwrite,
            )
        ):
            return CommandResult.err([{"kind": "error", "error": "selector_conflict"}])
    elif (
        sum(
            (
                command_input.resume,
                command_input.from_step is not None,
                command_input.only is not None,
            )
        )
        > 1
    ):
        return CommandResult.err([{"kind": "error", "error": "selector_conflict"}])
    if command_input.force and command_input.only is None:
        return CommandResult.err([{"kind": "error", "error": "force_requires_only"}])
    return None


def run_existing_workspace(
    command_input,
    ctx,
    cfg,
    run_dir: str,
    run_name: str,
    cli_overrides: dict,
    warning_records: list[dict],
    *,
    flow_config=None,
    workspace_registered: bool,
) -> CommandResult:
    """Run against an existing workspace: reconcile target vs persisted flow.

    Extends a proper-prefix target, resumes from the first non-Success step,
    no-ops when everything already succeeded, and fails divergent flows with
    flow_mismatch before any mutation.
    """

    if cli_overrides:
        return rejected_run_overrides(run_name, run_dir)
    if (
        command_input.from_step is not None
        or command_input.only is not None
        or command_input.to_step is not None
    ):
        from chipcompiler.cli.project.run_workspace import execute_workspace_run

        return execute_workspace_run(
            command_input,
            run_dir,
            run_name,
            project_dir=ctx.project_dir if ctx.project_state == "manifest" else None,
            ctx=ctx,
        )
    return _resume_existing_workspace(
        command_input,
        ctx,
        cfg,
        run_dir,
        run_name,
        warning_records,
        flow_config=flow_config,
        workspace_registered=workspace_registered,
    )


def _resume_existing_workspace(
    command_input,
    ctx,
    cfg,
    run_dir: str,
    run_name: str,
    warning_records: list[dict],
    *,
    flow_config,
    workspace_registered: bool,
) -> CommandResult:
    from chipcompiler.cli.core.records import warning_record

    if cfg.params_overrides:
        warning_records = [
            *warning_records,
            warning_record(
                "params_ignored_on_existing_run",
                reason="[params] in ecc.toml apply only to fresh runs; "
                "the workspace reuses its persisted home/params.toml",
            ),
        ]
    from chipcompiler.cli.core.records import error_record
    from chipcompiler.cli.project.pdk_root_persistence import missing_pdk_root_reason
    from chipcompiler.cli.project.spec_drift import workspace_spec_drift_warning

    pdk_root_reason = missing_pdk_root_reason(run_dir)
    if pdk_root_reason is not None:
        return CommandResult.err(
            [error_record("pdk_root_not_persisted", workspace=run_dir, reason=pdk_root_reason)]
        )
    spec_drift = workspace_spec_drift_warning(run_dir)
    if spec_drift is not None:
        warning_records = [*warning_records, spec_drift]

    target_section = (
        _workspace_flow_target(run_dir, flow_config, resume=command_input.resume)
        if command_input.preset is None
        else None
    )
    if target_section is None and not cfg.manifest_driven:
        # The target carries the preset plus the effective declared skipped
        # and inserted steps (already resolved through the shared
        # ecc.toml-over-manifest precedence onto the flow config), so an
        # existing workspace classifies against the same selection a fresh
        # creation would use.
        target_section = {"preset": cfg.flow_preset} if cfg.flow_preset else None
        if target_section is not None:
            target_section.update(_declared_selection(flow_config))
            for key, value in (
                ("skip_steps", cfg.flow_skip_steps),
                ("insert_steps", cfg.flow_insert_steps),
                ("no_clock", cfg.flow_no_clock),
                ("klayout_signoff", cfg.flow_klayout_signoff),
            ):
                if key not in target_section and f"flow.{key}" in cfg._explicit_keys:
                    target_section[key] = value

    from chipcompiler.cli.project.run_process import locked_run_session
    from chipcompiler.project.runtime_processes import RuntimeProcessError

    try:
        # §13.1 step 2: lock the Workspace across run-ID validation, optional
        # --log-file capture, preflight, and execution.
        with locked_run_session(command_input, run_dir) as run_log:
            return _execute_existing_run(
                command_input,
                ctx,
                cfg,
                run_dir,
                run_name,
                flow_config,
                target_section,
                warning_records,
                workspace_registered=workspace_registered,
                run_log=run_log,
            )
    except RuntimeProcessError as exc:
        from chipcompiler.cli.project.run_process import runtime_process_error_result

        return runtime_process_error_result(exc, workspace_id=run_name, workspace=run_dir)


def _execute_existing_run(
    command_input,
    ctx,
    cfg,
    run_dir: str,
    run_name: str,
    flow_config,
    target_section,
    warning_records: list[dict],
    *,
    workspace_registered: bool,
    run_log,
) -> CommandResult:
    from chipcompiler.cli.core.records import error_record

    project = ctx.project
    project_dir = ctx.project_dir
    warnings = list(warning_records)
    from chipcompiler.data import load_workspace
    from chipcompiler.data.schema_versions import UnsupportedSchemaVersionError
    from chipcompiler.data.workspace.config import (
        WorkspaceConfigError,
        WorkspaceFlowTargetError,
    )
    from chipcompiler.engine.reconcile import classify_workspace

    def mismatch_error(reason: str) -> CommandResult:
        if reason.startswith("unsupported_schema_version"):
            return CommandResult.err(
                [
                    error_record(
                        "unsupported_schema_version",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason=reason,
                    )
                ]
            )
        if reason.startswith("workspace_config_invalid"):
            return CommandResult.err(
                [
                    error_record(
                        "workspace_config_invalid",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason=reason,
                    )
                ]
            )
        if reason.startswith("flow_adopt_failed"):
            return CommandResult.err(
                [
                    error_record(
                        "flow_adopt_failed",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason=reason,
                    )
                ]
            )
        return CommandResult.err(
            [
                error_record(
                    "flow_mismatch",
                    workspace_id=run_name,
                    workspace=run_dir,
                    reason="the configured flow diverges from the persisted one",
                    overwrite=disclosure_cmd("ecc run --overwrite", project, ctx.run_id),
                    hint="use --overwrite to rebuild the workspace, or choose a new --workspace",
                )
            ]
        )

    # Pure-read preflight: reject a divergent flow before loading the workspace,
    # creating checklist state, or taking the lock.
    probe = classify_workspace(run_dir, target_section)
    if probe.outcome == "mismatch":
        return mismatch_error(probe.error or "flow_mismatch")

    # Execution ownership: ledger revalidation, reconciliation, and the engine
    # run all hold the workspace lock, so two `ecc run`
    # processes can never execute the same workspace concurrently.
    from chipcompiler.engine.reconcile import reconcile_workspace_locked
    from chipcompiler.utility.workspace_lock import workspace_lock

    with workspace_lock(Path(run_dir), blocking=not command_input.no_wait):
        from chipcompiler.cli.project.revision import expected_revision_error

        conflict = expected_revision_error(
            run_dir,
            command_input.expected_revision,
            workspace_id=run_name,
        )
        if conflict is not None:
            return conflict
        probe = classify_workspace(run_dir, target_section)
        if probe.outcome == "mismatch":
            return mismatch_error(probe.error or "flow_mismatch")

        try:
            workspace = load_workspace(run_dir)
            workspace.__dict__["_ecc_project_dir"] = project_dir
        except UnsupportedSchemaVersionError as exc:
            return CommandResult.err(
                [
                    error_record(
                        "unsupported_schema_version",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason=str(exc),
                    )
                ]
            )
        except (WorkspaceConfigError, WorkspaceFlowTargetError) as exc:
            return CommandResult.err(
                [
                    error_record(
                        "workspace_config_invalid",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason=str(exc),
                    )
                ]
            )
        except Exception as exc:
            # Mirrors run_workspace.py: an unloadable workspace (e.g. PDK
            # validation failing inside load_workspace) is a clean error
            # record, never a traceback.
            return CommandResult.err(
                [
                    error_record(
                        "invalid_workspace",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason=str(exc),
                    )
                ]
            )
        if workspace is None:
            return CommandResult.err(
                [
                    error_record(
                        "invalid_workspace",
                        workspace_id=run_name,
                        workspace=run_dir,
                    )
                ]
            )

        if cfg.params_overrides:
            # The warning was raised before the load; now that the persisted
            # parameters are available, attach the concrete divergence fixes.
            # The ecc.toml values stay ignored (semantics unchanged) — the
            # commands disclose how to apply them to this workspace.
            fixes = _diverging_workspace_param_fixes(
                workspace, run_name, cfg.params_overrides, project
            )
            if fixes:
                for warning in warnings:
                    if warning.get("warning") == "params_ignored_on_existing_run":
                        warning["diverging_params"] = ", ".join(key for key, _cmd in fixes)
                        warning["fix"] = "; ".join(cmd for _key, cmd in fixes)

        result = reconcile_workspace_locked(run_dir, target_section)
        if result.outcome == "mismatch":
            return mismatch_error(result.error or "flow_mismatch")

        if not result.persisted:
            # An existing run directory whose flow ledger has no steps cannot be
            # resumed or extended — nothing valid was persisted.
            return CommandResult.err(
                [
                    error_record(
                        "invalid_flow_json",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason="the persisted flow has no steps",
                        overwrite=disclosure_cmd("ecc run --overwrite", project, ctx.run_id),
                    )
                ]
            )

        from chipcompiler.cli.project.config import resolve_max_parallel_steps
        from chipcompiler.cli.project.run_workspace import stale_resume_error
        from chipcompiler.cli.rendering.progress import (
            preserve_cli_stdio,
            run_with_step_progress,
        )
        from chipcompiler.engine import EngineFlow
        from chipcompiler.engine.rerun import (
            bounded_resume_names,
            run_from,
            run_only,
            run_resume,
            selected_step_names,
        )

        try:
            from contextlib import nullcontext

            if workspace_registered:
                from chipcompiler.cli.project.run_process import managed_run_process

                process_context = managed_run_process(
                    command_input,
                    project_dir,
                    run_name,
                    workspace,
                    workspace_path=run_dir,
                    run_log=run_log,
                )
            else:
                process_context = nullcontext()
            with process_context as outcome:
                stale = stale_resume_error(
                    command_input, run_dir, run_name, result, warnings, outcome
                )
                if stale is not None:
                    return stale
                engine_flow = EngineFlow(workspace=workspace)
                engine_flow.max_parallel_steps = resolve_max_parallel_steps(cfg)
                flow_ok = True
                failed_step = None
                ran_steps: tuple[str, ...] = ()
                selected: list[str] = []
                executed_any = False
                explicit_selector = (
                    command_input.only is not None or command_input.from_step is not None
                )
                # F06 / R10-06: Re-read the ledger and verify generation resume eligibility BEFORE
                # accepting a no-op decision so a corrupted committed prefix is re-executed.
                engine_flow.load()
                if command_input.only is not None:
                    selected = selected_step_names(
                        engine_flow,
                        only=command_input.only,
                        force=command_input.force,
                    )
                elif command_input.from_step is not None:
                    selected = selected_step_names(
                        engine_flow,
                        from_step=command_input.from_step,
                        through=command_input.to_step,
                    )
                else:
                    through = result.target[-1] if result.target else None
                    if through is not None:
                        selected = bounded_resume_names(engine_flow, through)
                    else:
                        selected = selected_step_names(engine_flow)

                if result.outcome != "no_op" or explicit_selector or selected:
                    executed_any = bool(selected)
                    from chipcompiler.cli.project.run_preflight import (
                        build_run_preflight,
                        preflight_failure,
                    )

                    preflight = build_run_preflight(
                        engine_flow,
                        selected,
                        only=command_input.only,
                        warnings=warnings,
                        force=command_input.force,
                    )
                    failure = preflight_failure(preflight)
                    if failure is not None:
                        if outcome is not None:
                            outcome.error = {"code": failure["error"], "message": failure["reason"]}
                        return CommandResult.err(
                            warnings
                            + [
                                error_record(
                                    failure["error"],
                                    workspace_id=run_name,
                                    workspace=run_dir,
                                    reason=failure["reason"],
                                    **(
                                        {"doctor": disclosure_cmd("ecc doctor", project)}
                                        if failure["error"] == "env_not_ready"
                                        else {}
                                    ),
                                    **(
                                        {"missing_inputs": failure["missing_inputs"]}
                                        if "missing_inputs" in failure
                                        else {}
                                    ),
                                )
                            ]
                            + preflight["issues"]
                        )

                    if selected:
                        engine_flow.create_step_workspaces(executable_steps=set(selected))

                    with preserve_cli_stdio():
                        if command_input.only is not None:
                            run_result = run_with_step_progress(
                                run_only,
                                engine_flow,
                                ctx,
                                ctx.project,
                                command_input.only,
                                force=command_input.force,
                            )
                        elif command_input.from_step is not None:
                            run_result = run_with_step_progress(
                                run_from,
                                engine_flow,
                                ctx,
                                ctx.project,
                                command_input.from_step,
                                through=command_input.to_step,
                            )
                        else:
                            through = result.target[-1] if result.target else None
                            run_result = run_with_step_progress(
                                run_resume,
                                engine_flow,
                                ctx,
                                ctx.project,
                                through=through,
                            )
                    flow_ok = run_result.ok
                    failed_step = run_result.failed
                    ran_steps = run_result.executed
                    if outcome is not None:
                        outcome.record_execution(
                            succeeded=flow_ok, failed_step_error=run_result.failed_step_error
                        )
                elif outcome is not None:
                    outcome.record_execution(succeeded=flow_ok)
        except Exception as exc:
            from chipcompiler.project.runtime_processes import RuntimeProcessError

            if isinstance(exc, RuntimeProcessError):
                from chipcompiler.cli.project.run_process import runtime_process_error_result

                return runtime_process_error_result(exc, workspace_id=run_name, workspace=run_dir)
            return CommandResult.err(
                warnings
                + [
                    error_record(
                        "flow_failed",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason=str(exc),
                    )
                ]
            )

        record: dict = {
            "workspace_id": run_name,
            "status": "success" if flow_ok else "failed",
            "workspace": run_dir,
            "inspect_cmd": disclosure_cmd("ecc status", project, ctx.run_id),
            "log_cmd": disclosure_cmd("ecc log", project, ctx.run_id),
            **run_event_fields(run_dir, outcome),
        }
        if not flow_ok:
            record.update(
                run_failure_fields(
                    engine_flow.workspace.flow.data,
                    failed_step,
                    project=project,
                    workspace=ctx.run_id,
                    json_output=ctx.output_mode is OutputMode.JSON,
                )
            )
        if (
            result.outcome == "no_op"
            and not explicit_selector
            and not executed_any
            and not ran_steps
        ):
            record["no_op"] = True
        if result.appended:
            record["appended_steps"] = list(result.appended)
        notices = run_notice_records(engine_flow, (*ran_steps, failed_step))
        records = warnings + [record] + notices
        if not flow_ok:
            from chipcompiler.cli.core.exit_codes import (
                EXIT_OOM_KILLED,
                EXIT_TIMEOUT,
                EXIT_TOOL_CRASH,
                exit_code_for_arbitration,
            )

            exit_code = 1
            # Project authoritative ECC CLI exit code from D5 arbitration / failure facts (P0-N05).
            step_records = (engine_flow.workspace.flow.data or {}).get("steps", [])
            failed_entry = next(
                (s for s in step_records if isinstance(s, dict) and s.get("name") == failed_step),
                None,
            )
            failure_info = failed_entry.get("failure") if isinstance(failed_entry, dict) else None
            obs_info = (
                failed_entry.get("resource_observation") if isinstance(failed_entry, dict) else None
            )
            if isinstance(obs_info, dict) and isinstance(obs_info.get("arbitration"), dict):
                exit_code = exit_code_for_arbitration(obs_info["arbitration"])
            elif isinstance(failure_info, dict):
                f_code = str(failure_info.get("code") or "")
                f_kind = str(failure_info.get("kind") or "")
                if f_code == "resource.oom_killed":
                    exit_code = EXIT_OOM_KILLED
                elif f_code in {"resource.step_timeout", "runtime.timeout"}:
                    exit_code = EXIT_TIMEOUT
                elif f_kind == "tool_crash" or f_code in {
                    "tool.segfault",
                    "tool.abort",
                    "tool.bus_error",
                    "tool.floating_point_exception",
                    "tool.illegal_instruction",
                }:
                    exit_code = EXIT_TOOL_CRASH
            return CommandResult.err(records, exit_code=exit_code)
        return CommandResult.ok(records)
