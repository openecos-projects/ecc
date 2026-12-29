#!/usr/bin/env python

"""Explicit ``ecc run --workspace`` execution.

The command handler validates selectors; this module owns the workspace
lifecycle under the sibling workspace lock (``<workspace>.lock``):
re-probe, load, reconcile against the workspace's persisted target, and
execute — the default resume bounded to the reconciled target so a wider
persisted ledger is never re-run or invalidated past it. Two runs of the
same workspace (or an overwrite replacing it) serialize on the
lock. Imported lazily by the run handler; keep module-level imports cheap.
"""

import os
from pathlib import Path
from typing import TYPE_CHECKING

from chipcompiler.cli.core.types import CommandResult

if TYPE_CHECKING:
    from chipcompiler.cli.core.inputs import RunInput
    from chipcompiler.cli.project.run_process import RunOutcome
    from chipcompiler.engine.reconcile import ReconcileResult


def execute_workspace_run(
    command_input,
    workspace_path: str,
    workspace_id: str | None = None,
    *,
    project_dir: str | None = None,
    ctx=None,
) -> CommandResult:
    """Reconcile and execute a registered project workspace.

    Selector validity was already checked by the handler. Explicit
    selectors (--from/--only) re-execute on request; the default resume
    runs only within the reconciled target range. Manifest projects register
    the active process in project.json without writing flow status there.
    """
    from chipcompiler.cli.project.run_process import locked_run_session
    from chipcompiler.project.runtime_processes import RuntimeProcessError

    workspace_path = os.path.abspath(workspace_path)
    try:
        # §13.1 step 2: lock the Workspace across run-ID validation, optional
        # --log-file capture, preflight, and execution.
        with locked_run_session(command_input, workspace_path) as run_log:
            return _execute_workspace_run(
                command_input,
                workspace_path,
                workspace_id,
                project_dir=project_dir,
                run_log=run_log,
                ctx=ctx,
            )
    except RuntimeProcessError as exc:
        from chipcompiler.cli.project.run_process import runtime_process_error_result

        return runtime_process_error_result(
            exc,
            workspace_id=workspace_id or "default",
            workspace=workspace_path,
        )


def stale_resume_error(
    command_input: "RunInput",
    workspace_path: str,
    workspace_id: str,
    reconciliation: "ReconcileResult",
    warnings: list[dict],
    outcome: "RunOutcome | None",
) -> CommandResult | None:
    """Reject reuse of stale successes, never an explicit recovery or a suffix being rerun."""
    if command_input.from_step is not None or command_input.only is not None:
        return None

    from chipcompiler.cli.core.records import error_record
    from chipcompiler.data.flow.document import load_flow_document
    from chipcompiler.data.types import is_finished_step_state
    from chipcompiler.engine.rerun import _through_name_index
    from chipcompiler.engine.signoff.readiness import evaluate_workspace_freshness

    root = Path(workspace_path)
    steps = load_flow_document(root / "home/flow.json").get("steps", [])
    step_names = [step["name"] for step in steps]
    end = (
        _through_name_index(step_names, command_input.to_step)
        if command_input.to_step is not None and command_input.to_step in step_names
        else len(steps) - 1
    )
    target = reconciliation.target
    skipped_success_targets: set[str] = set()
    for step in steps[: end + 1]:
        # run_resume re-executes the entire suffix from the first unfinished step.
        if reconciliation.outcome != "no_op" and not is_finished_step_state(step["state"]):
            break
        name = step["name"]
        if step["state"] == "Success" and (not target or name in target):
            skipped_success_targets.add(name)
    if not skipped_success_targets:
        return None
    freshness = evaluate_workspace_freshness(root, steps, target_steps=skipped_success_targets)
    if not freshness.stale_steps:
        return None
    reason = (
        f"upstream runs changed for {', '.join(freshness.stale_steps)}; run {freshness.rerun_cmd}"
    )
    if outcome is not None:
        outcome.error = {"code": "flow_stale", "message": reason}
    error = error_record(
        "flow_stale",
        workspace_id=workspace_id,
        workspace=workspace_path,
        reason=reason,
        stale_steps=list(freshness.stale_steps),
        earliest_step=freshness.earliest_step,
        rerun_cmd=freshness.rerun_cmd,
    )
    return CommandResult.err([*warnings, error])


def _execute_workspace_run(
    command_input,
    workspace_path: str,
    workspace_id: str | None,
    *,
    project_dir: str | None,
    run_log,
    ctx,
) -> CommandResult:
    from chipcompiler.cli.project.config import resolve_max_parallel_steps
    from chipcompiler.data.schema_versions import UnsupportedSchemaVersionError
    from chipcompiler.data.workspace.config import (
        WorkspaceConfigError,
        WorkspaceFlowTargetError,
    )
    from chipcompiler.engine import EngineFlow, rerun
    from chipcompiler.engine.reconcile import (
        classify_workspace,
        proposed_step_names,
        reconcile_workspace_locked,
    )
    from chipcompiler.storage.workspace import load_workspace
    from chipcompiler.utility.workspace_lock import workspace_lock

    warnings: list[dict] = []

    def error(kind: str, **fields) -> CommandResult:
        return CommandResult.err([{"kind": "error", "error": kind, **fields}] + warnings)

    # The run's project config; None for a manifest project that declares no
    # ecc.toml, where the code default applies. Resolved before anything is
    # locked or registered, so an unusable value is a plain config error.
    try:
        max_parallel_steps = resolve_max_parallel_steps(getattr(ctx, "config", None))
    except ValueError as exc:
        return error("config_error", reason=str(exc))

    workspace_path = os.path.abspath(workspace_path)

    from chipcompiler.cli.project.pdk_root_persistence import missing_pdk_root_reason
    from chipcompiler.cli.project.spec_drift import workspace_spec_drift_warning

    pdk_root_reason = missing_pdk_root_reason(workspace_path)
    if pdk_root_reason is not None:
        return error("pdk_root_not_persisted", workspace=workspace_path, reason=pdk_root_reason)
    spec_drift = workspace_spec_drift_warning(workspace_path)
    if spec_drift is not None:
        warnings.append(spec_drift)

    def mismatch_error(reason: str) -> CommandResult:
        if reason.startswith("unsupported_schema_version"):
            return error("unsupported_schema_version", workspace=workspace_path, reason=reason)
        if reason.startswith("workspace_config_invalid"):
            return error("workspace_config_invalid", workspace=workspace_path, reason=reason)
        if reason.startswith("flow_adopt_failed"):
            return error("flow_adopt_failed", workspace=workspace_path, reason=reason)
        return error(
            "flow_mismatch",
            workspace=workspace_path,
            reason="the workspace flow target diverges from the persisted flow",
        )

    extend_to = command_input.to_step if command_input.only is None else None

    # Pure-read preflight: reject a divergent flow before loading the workspace,
    # creating checklist state, or taking the lock.
    probe = classify_workspace(workspace_path, extend_to=extend_to)
    if probe.outcome == "mismatch":
        return mismatch_error(probe.error or "")

    # An absent workspace fails before the lock: taking the sibling lock
    # would create the lock file (and its parent directories) for a command
    # that has nothing to run — a failed command must not mutate the tree.
    if not os.path.isdir(workspace_path):
        return error("invalid_workspace", workspace=workspace_path)

    # Everything from here holds the workspace lock: two runs of the same
    # workspace never execute concurrently, and an overwrite replacing the tree
    # serializes against this execution.
    with workspace_lock(Path(workspace_path), blocking=not command_input.no_wait):
        from chipcompiler.cli.project.revision import expected_revision_error

        conflict = expected_revision_error(
            workspace_path,
            command_input.expected_revision,
            workspace_id=workspace_id,
        )
        if conflict is not None:
            return conflict
        # Re-probe under the lock: a concurrent reconcile may have changed
        # the classification since the preflight read.
        probe = classify_workspace(workspace_path, extend_to=extend_to)
        if probe.outcome == "mismatch":
            return mismatch_error(probe.error or "")

        proposed_steps = proposed_step_names(probe)
        if proposed_steps:
            try:
                rerun.validate_step_selection(
                    proposed_steps,
                    from_step=command_input.from_step,
                    through=command_input.to_step,
                    only=command_input.only,
                )
            except ValueError as exc:
                return error("unknown_step", workspace=workspace_path, reason=str(exc))

        try:
            workspace = load_workspace(workspace_path)
        except UnsupportedSchemaVersionError as exc:
            return error("unsupported_schema_version", workspace=workspace_path, reason=str(exc))
        except (WorkspaceConfigError, WorkspaceFlowTargetError) as exc:
            return error("workspace_config_invalid", workspace=workspace_path, reason=str(exc))
        except Exception as exc:
            return error("invalid_workspace", workspace=workspace_path, reason=str(exc))
        if workspace is None:
            return error("invalid_workspace", workspace=workspace_path)
        workspace.__dict__["_ecc_project_dir"] = project_dir

        # Extend/resume against the workspace's own persisted flow target
        # before building the engine flow, so appended steps are visible.
        reconcile_result = reconcile_workspace_locked(workspace_path, extend_to=extend_to)
        if not reconcile_result.ok:
            return mismatch_error(reconcile_result.error or "")
        outcome = None

        def run_failed(
            kind: str,
            reason: str | None = None,
            *,
            details=(),
            **fields,
        ) -> CommandResult:
            if outcome is not None:
                outcome.error = {"code": kind, "message": reason or ""}
            return CommandResult.err(
                [
                    {
                        "kind": "error",
                        "error": kind,
                        "workspace": workspace_path,
                        **({"reason": reason} if reason else {}),
                        **fields,
                    }
                ]
                + list(details)
                + warnings
            )

        try:
            from contextlib import nullcontext

            if project_dir is not None and workspace_id:
                from chipcompiler.cli.project.run_process import managed_run_process

                process_context = managed_run_process(
                    command_input,
                    project_dir,
                    workspace_id,
                    workspace,
                    workspace_path=workspace_path,
                    run_log=run_log,
                )
            else:
                process_context = nullcontext()
            with process_context as outcome:
                stale = stale_resume_error(
                    command_input,
                    workspace_path,
                    workspace_id or "default",
                    reconcile_result,
                    warnings,
                    outcome,
                )
                if stale is not None:
                    return stale
                if (
                    reconcile_result.outcome == "no_op"
                    and reconcile_result.persisted
                    and command_input.from_step is None
                    and command_input.only is None
                ):
                    if outcome is not None:
                        outcome.record_execution(succeeded=True)
                    return CommandResult.ok(
                        warnings
                        + [
                            {
                                "workspace_id": workspace_id or "default",
                                "status": "success",
                                "workspace": workspace_path,
                                "executed_steps": [],
                                "no_op": True,
                            }
                        ]
                    )

                engine_flow = EngineFlow(workspace=workspace)
                engine_flow.max_parallel_steps = max_parallel_steps
                if not engine_flow.has_init():
                    return run_failed("missing_flow")

                through = command_input.to_step
                if (
                    command_input.from_step is None
                    and command_input.only is None
                    and through is None
                ):
                    through = reconcile_result.target[-1] if reconcile_result.target else None
                try:
                    selected = rerun.selected_step_names(
                        engine_flow,
                        from_step=command_input.from_step,
                        through=through,
                        only=command_input.only,
                        force=command_input.force,
                    )
                except ValueError as exc:
                    return run_failed("unknown_step", str(exc))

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
                    from chipcompiler.cli.core.output import disclosure_cmd

                    return run_failed(
                        failure["error"],
                        failure["reason"],
                        details=preflight["issues"],
                        **(
                            {"doctor": disclosure_cmd("ecc doctor", getattr(ctx, "project", None))}
                            if failure["error"] == "env_not_ready"
                            else {}
                        ),
                        **(
                            {"missing_inputs": failure["missing_inputs"]}
                            if "missing_inputs" in failure
                            else {}
                        ),
                    )

                from chipcompiler.cli.rendering.progress import (
                    preserve_cli_stdio,
                    run_with_step_progress,
                )

                try:
                    with preserve_cli_stdio():
                        if selected:
                            engine_flow.create_step_workspaces(executable_steps=set(selected))
                        if command_input.only is not None:
                            result = run_with_step_progress(
                                rerun.run_only,
                                engine_flow,
                                ctx,
                                getattr(ctx, "project", None),
                                command_input.only,
                                force=command_input.force,
                            )
                        elif command_input.from_step is not None:
                            result = run_with_step_progress(
                                rerun.run_from,
                                engine_flow,
                                ctx,
                                getattr(ctx, "project", None),
                                command_input.from_step,
                                through=command_input.to_step,
                            )
                        else:
                            result = run_with_step_progress(
                                rerun.run_resume,
                                engine_flow,
                                ctx,
                                getattr(ctx, "project", None),
                                through=through,
                            )
                except ValueError as exc:
                    return run_failed("step_unavailable", str(exc))
                if outcome is not None:
                    outcome.record_execution(
                        succeeded=result.ok, failed_step_error=result.failed_step_error
                    )
        except Exception as exc:
            from chipcompiler.project.runtime_processes import RuntimeProcessError

            if isinstance(exc, RuntimeProcessError):
                from chipcompiler.cli.project.run_process import runtime_process_error_result

                return runtime_process_error_result(
                    exc,
                    workspace_id=workspace_id or "default",
                    workspace=workspace_path,
                )
            return run_failed("flow_failed", str(exc))
    from chipcompiler.cli.inspection.failure import run_event_fields, run_failure_fields
    from chipcompiler.cli.inspection.notices import run_notice_records

    json_output = bool(getattr(command_input.output, "json", False))
    record = {
        "workspace_id": workspace_id or "default",
        "status": "success" if result.ok else "failed",
        "workspace": workspace_path,
        "executed_steps": list(result.executed),
        "no_op": result.ok and not result.executed,
        **run_event_fields(workspace_path, outcome),
    }
    if json_output:
        from chipcompiler.cli.project.run_preflight import output_paths

        record["preflight"] = preflight
        record["output_paths"] = output_paths(engine_flow, list(result.executed))
    notices = run_notice_records(engine_flow, (*result.executed, result.failed))
    if result.ok:
        return CommandResult.ok([record] + warnings + notices)
    record["failed_step"] = result.failed
    record.update(
        run_failure_fields(
            engine_flow.workspace.flow.data,
            result.failed,
            project=getattr(ctx, "project", None),
            workspace=workspace_id,
            json_output=json_output,
        )
    )
    return CommandResult.err([record] + warnings + notices)
