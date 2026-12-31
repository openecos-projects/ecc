import os

from chipcompiler.cli.core.inputs import (
    ConfigInput,
    LogInput,
    StatusInput,
)
from chipcompiler.cli.core.output import (
    disclosure_cmd,
    flow_step_status,
)
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult, OutputMode


def _config_error_result(ctx: CommandContext, reason: str) -> CommandResult:
    return CommandResult.err(
        [
            error_record(
                "config_error",
                reason=reason,
                inspect=disclosure_cmd("ecc check", ctx.project),
            )
        ]
    )


def _manifest_error_result(ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.core.records import manifest_error_record

    return CommandResult.err(
        [
            manifest_error_record(
                ctx.manifest_error or "",
                inspect=disclosure_cmd("ecc status", ctx.project, ctx.run_id),
            )
        ]
    )


def _resolve_readonly_run_dir(command_input, ctx: CommandContext) -> str:
    """Return the manifest-selected workspace without loading it."""
    _ = command_input
    return ctx.run_dir


def status(command_input: StatusInput, ctx: CommandContext) -> CommandResult:
    run_dir = _resolve_readonly_run_dir(command_input, ctx)
    if reason := ctx.config_read_error:
        return _config_error_result(ctx, reason)
    if ctx.manifest_error:
        return _manifest_error_result(ctx)

    from chipcompiler.analysis.diagnostics.evidence import step_checklist_projection
    from chipcompiler.cli.inspection.failure import failure_fields
    from chipcompiler.cli.inspection.notices import status_notice_fields
    from chipcompiler.cli.inspection.runtime import runtime_fields
    from chipcompiler.project.records.manifest import (
        ManifestError,
        ManifestWorkspace,
        load_manifest,
    )
    from chipcompiler.project.workspace_state import (
        project_workspace_state,
        read_workspace_flow_ledger,
    )

    display_run = ctx.run_id or os.path.basename(run_dir)
    project = ctx.project
    manifest = None
    if ctx.project_state == "manifest":
        try:
            manifest = load_manifest(ctx.project_dir)
        except ManifestError as exc:
            return CommandResult.err([error_record("manifest_invalid", reason=str(exc))])
        entry = next(
            (
                w
                for w in manifest.workspaces
                if w.workspace_id == ctx.run_id and w.workspace_path == run_dir
            ),
            None,
        )
        if entry is None:
            return CommandResult.err(
                [error_record("workspace_not_declared", workspace_id=ctx.run_id)]
            )
    else:
        entry = ManifestWorkspace(display_run, run_dir, "", "", "not_started")

    ledger = read_workspace_flow_ledger(run_dir, validate_records=True)
    state = project_workspace_state(manifest, entry, ledger=ledger)
    if not state.archived and ledger.availability != "available":
        from chipcompiler.cli.core.invocation import workspace_schema_failure

        if failure := workspace_schema_failure(ctx):
            return failure
    # Unlike list/report, status describes execution even for archived workspaces.
    running = state.run_state in {"running", "running_remote"}
    run_status = ledger.raw_flow_status or state.flow_state
    if running:
        run_status = "running"
    elif state.runtime.needs_attention:
        run_status = "orphaned"
    summary = {
        "workspace_id": display_run,
        "status": run_status,
        "workspace": run_dir,
        "flow_state": state.flow_state,
        "run_state": state.run_state,
        **runtime_fields(state, ctx.project_dir),
    }
    if state.archived:
        summary["archived"] = True
    if run_status == "missing":
        summary["start_cmd"] = disclosure_cmd("ecc run", project, ctx.run_id)
        return CommandResult.err([summary])

    summary["inspect_cmd"] = disclosure_cmd("ecc status", project, ctx.run_id)
    summary["log_cmd"] = disclosure_cmd("ecc log", project, ctx.run_id)
    records = [summary]
    if ledger.availability != "available":
        if running and ledger.availability == "missing":
            return CommandResult.ok(records)
        return CommandResult.err(records)

    steps = list(ledger.steps)
    stale = _stale_steps(run_dir, steps)
    for step in steps:
        step_token = step.get("name", "")
        record = {
            "step": step_token,
            "tool": step.get("tool", ""),
            "status": flow_step_status(step.get("state", "")),
            "runtime": step.get("runtime", "") or None,
            "log_cmd": disclosure_cmd(f"ecc log {step_token}", project, ctx.run_id),
        }
        stale_step = stale.get(str(step.get("name", "")))
        if stale_step is not None:
            record.update(stale=True, stale_from=_stale_sources(stale_step))
            if "rerun_cmd" not in summary:
                summary["rerun_cmd"] = disclosure_cmd(
                    f"ecc run --from {step_token}", project, ctx.run_id
                )
        projection = step_checklist_projection(step)
        if projection is not None:
            record.update(
                checklist_status=projection.get("status"),
                checklist_blocked=bool(projection.get("blocked")),
                checklist_failed_items=projection.get("failed_items", []),
            )
        json_output = ctx.output_mode is OutputMode.JSON
        record.update(failure_fields(step, json_output=json_output))
        record.update(status_notice_fields(step, json_output=json_output))
        records.append(record)

    return CommandResult.ok(records)


def _stale_steps(run_dir: str, steps: list[dict]) -> dict:
    """Ledger steps built from upstream runs that changed since, by step name."""
    from pathlib import Path

    from chipcompiler.data.step import recorded_step_directory
    from chipcompiler.storage.artifacts.stale import stale_steps

    try:
        directories = [recorded_step_directory(step) for step in steps]
    except ValueError:
        # A ledger naming an unsafe directory is reported by the commands that
        # use it; status still shows the step states.
        return {}
    return {stale.step: stale for stale in stale_steps(Path(run_dir), directories)}


def _stale_sources(stale_step) -> list[str]:
    """The upstream step directories whose runs changed, or that are stale themselves."""
    changed = [changed.step_directory for changed in stale_step.changed_inputs]
    return list(dict.fromkeys([*changed, *stale_step.stale_upstream]))


def log(command_input: LogInput, ctx: CommandContext) -> CommandResult:
    run_dir = _resolve_readonly_run_dir(command_input, ctx)
    if reason := ctx.config_read_error:
        return _config_error_result(ctx, reason)
    if ctx.manifest_error:
        return _manifest_error_result(ctx)

    from chipcompiler.cli.inspection.discovery import (
        discover_logs,
        discover_step_dirs,
        get_flow_step_names,
        listing_step_order,
    )
    from chipcompiler.cli.inspection.log_view import build_log_records, error_lines

    requested_step_token = command_input.step
    project = ctx.project
    if command_input.events:
        return _log_events(command_input, ctx, run_dir)

    if requested_step_token is None:
        records = []

        for lf in discover_logs(run_dir):
            records.append(
                {
                    "log": os.path.relpath(lf, run_dir),
                    "inspect_cmd": disclosure_cmd("ecc log", project, ctx.run_id),
                }
            )

        for token in listing_step_order(run_dir):
            for lf in discover_logs(run_dir, token):
                records.append(
                    {
                        "step": token,
                        "source": os.path.relpath(lf, run_dir),
                        "inspect_cmd": disclosure_cmd(f"ecc log {token}", project, ctx.run_id),
                    }
                )

        if not records:
            return CommandResult.ok(
                [
                    {
                        "log_status": "no_logs",
                        "workspace": run_dir,
                        "run": disclosure_cmd("ecc run", project, ctx.run_id),
                    }
                ]
            )
        return CommandResult.ok(records)
    step_token = str(requested_step_token)
    step_dirs = discover_step_dirs(run_dir)
    if step_token not in step_dirs:
        flow_steps = get_flow_step_names(run_dir)
        if step_token in flow_steps:
            return CommandResult.err(
                [
                    {
                        "step": requested_step_token,
                        "log_status": "missing",
                        "inspect_cmd": disclosure_cmd(
                            f"ecc log {requested_step_token}", project, ctx.run_id
                        ),
                    }
                ]
            )
        return CommandResult.err(
            [
                error_record(
                    "unknown_step",
                    step=requested_step_token,
                    inspect_cmd=disclosure_cmd("ecc status", project, ctx.run_id),
                )
            ]
        )

    log_files = discover_logs(run_dir, step_token)
    if not log_files:
        return CommandResult.err(
            [
                {
                    "step": requested_step_token,
                    "log_status": "missing",
                    "source": os.path.relpath(
                        os.path.join(step_dirs[step_token], "log"),
                        run_dir,
                    ),
                    "inspect_cmd": disclosure_cmd(
                        f"ecc log {requested_step_token}", project, ctx.run_id
                    ),
                }
            ]
        )

    inspect_cmd = disclosure_cmd(f"ecc log {requested_step_token}", project, ctx.run_id)

    all_records = []
    for lf in log_files:
        source = os.path.relpath(lf, run_dir)
        try:
            with open(lf, errors="replace") as f:
                raw = f.read().splitlines()
        except OSError as exc:
            return CommandResult.err(
                [
                    {
                        "step": requested_step_token,
                        "log_status": "unreadable",
                        "source": source,
                        "error": str(exc),
                        "inspect_cmd": inspect_cmd,
                    }
                ]
            )
        if not raw:
            continue
        all_records.extend(build_log_records(requested_step_token, source, raw, inspect_cmd))

    if not all_records:
        return CommandResult.ok(
            [
                {
                    "step": requested_step_token,
                    "log_status": "empty",
                    "inspect_cmd": inspect_cmd,
                }
            ]
        )
    if command_input.errors:
        # The reason ECC recorded comes first: it is not always a line of the log.
        all_records = _recorded_failure(run_dir, step_token, ctx, inspect_cmd) + error_lines(
            all_records, command_input.limit
        )
        if not all_records:
            return CommandResult.ok(
                [
                    {
                        "step": requested_step_token,
                        "log_status": "no_errors",
                        "inspect_cmd": inspect_cmd,
                    }
                ]
            )
    elif command_input.limit:
        all_records = all_records[-command_input.limit :]

    return CommandResult.ok(all_records)


def _recorded_failure(
    run_dir: str, step_token: str, ctx: CommandContext, inspect_cmd: str
) -> list[dict]:
    """The failure record of a failed step, as the first record of ``ecc log STEP --errors``."""
    from chipcompiler.cli.inspection.discovery import _safe_steps, read_flow_json
    from chipcompiler.cli.inspection.failure import failure_fields

    flow_data = read_flow_json(run_dir)
    steps = _safe_steps(flow_data) if isinstance(flow_data, dict) else []
    record = next((step for step in steps if step.get("name") == step_token), None)
    fields = failure_fields(record, json_output=ctx.output_mode is OutputMode.JSON)
    if not fields:
        return []
    return [{"step": step_token, **fields, "inspect_cmd": inspect_cmd}]


def _log_events(command_input: LogInput, ctx: CommandContext, run_dir: str) -> CommandResult:
    from chipcompiler.cli.inspection.discovery import get_flow_step_names
    from chipcompiler.cli.inspection.event_view import (
        event_records,
        events_file,
        read_events,
        select_events,
    )

    step = command_input.step
    if step is not None and step not in get_flow_step_names(run_dir):
        return CommandResult.err(
            [
                error_record(
                    "unknown_step",
                    step=step,
                    inspect_cmd=disclosure_cmd("ecc status", ctx.project, ctx.run_id),
                )
            ]
        )
    path = events_file(run_dir, command_input.run_id)
    if path is None and command_input.run_id:
        return CommandResult.err(
            [error_record("run_not_found", run_id=command_input.run_id, workspace=run_dir)]
        )
    if path is None:
        return CommandResult.ok(
            [
                {
                    "log_status": "no_events",
                    "workspace": run_dir,
                    "run": disclosure_cmd("ecc run", ctx.project, ctx.run_id),
                }
            ]
        )
    events = select_events(
        read_events(path),
        step=step,
        types=command_input.types,
        level=command_input.level,
        limit=command_input.limit,
    )
    source = os.path.relpath(path, run_dir)
    if not events:
        return CommandResult.ok([{"log_status": "no_matching_events", "source": source}])
    return CommandResult.ok(
        event_records(
            events,
            workspace_dir=run_dir,
            path=path,
            json_output=ctx.output_mode is OutputMode.JSON,
        )
    )


def config(command_input: ConfigInput, ctx: CommandContext) -> CommandResult:
    run_dir = _resolve_readonly_run_dir(command_input, ctx)
    if ctx.manifest_error:
        return _manifest_error_result(ctx)

    from chipcompiler.cli.inspection.config_view import (
        build_project_config_items,
        build_step_config_items,
    )

    step_token = command_input.step
    project = ctx.project

    resolved = None
    layer_warnings: list[dict] = []
    if ctx.project_state == "manifest":
        # The view must show the EFFECTIVE config — the same layering
        # check/run resolve — not the bare ecc.toml (or missing_config on
        # a manifest-only project).
        from chipcompiler.cli.project import effective_config

        resolved_cfg = effective_config.resolve_effective_config(ctx, ctx.run_id, ctx.config)
        if isinstance(resolved_cfg, CommandResult):
            return resolved_cfg
        cfg_override, flow_override, layer_warnings = resolved_cfg
        resolved = (cfg_override, flow_override)

    if step_token is not None:
        items, rc = build_step_config_items(
            run_dir,
            step_token,
            project,
            ctx.run_id,
            ctx.project_dir,
        )
    else:
        items, rc = build_project_config_items(
            ctx.project_dir,
            run_dir,
            project,
            ctx.run_id,
            resolved=resolved,
        )

    if rc != 0:
        first = items[0] if items else {}
        status_value = first.get("status")
        if status_value == "unknown_step":
            return CommandResult.err(
                [
                    error_record(
                        "unknown_step",
                        step=first.get("step", ""),
                        inspect=disclosure_cmd("ecc status", project, ctx.run_id),
                    )
                ]
            )
        if status_value == "missing_config":
            return CommandResult.err(
                [
                    error_record(
                        "missing_config",
                        inspect=disclosure_cmd("ecc check", project),
                    )
                ]
            )
        if status_value == "invalid_config":
            # Every invalid_config record the view supplies becomes a standard
            # error record; raw view items must never leak to the output.
            records = [
                error_record(
                    "invalid_config",
                    inspect=disclosure_cmd("ecc check", project),
                    **({"reason": item["reason"]} if item.get("reason") else {}),
                )
                for item in items
                if item.get("status") == "invalid_config"
            ]
            return CommandResult.err(records)
        if status_value == "invalid_flow_json":
            # An absolute selector stays absolute in the hint: its basename
            # would name a directory inside the project instead.
            selector = run_dir if ctx.workspace_path_explicit else ctx.run_id
            return CommandResult.err(
                [
                    error_record(
                        "invalid_flow_json",
                        reason="home/flow.json is not a valid flow ledger",
                        inspect=disclosure_cmd("ecc status", project, selector),
                    )
                ]
            )
        return CommandResult.err(items)

    if not items:
        return CommandResult.ok([{"config_status": "none"}])

    first = items[0]
    if first.get("config_status") == "none":
        return CommandResult.ok(
            [
                {
                    "step": first["step"],
                    "config_status": "none",
                }
            ]
        )

    records = []
    for item in items:
        if item.get("kind") == "param":
            records.append(
                {
                    "kind": "param",
                    "config": item["key"],
                    "key": item["key"],
                    "scope": item["scope"],
                    "value": item["value"],
                    "default": item.get("default"),
                    "source": item["source"],
                    "maps_to": item.get("maps_to"),
                    "inspect": item.get("inspect_cmd"),
                }
            )
        elif item.get("scope") == "project":
            records.append(
                {
                    "config": item["key"],
                    "scope": "project",
                    "value": item["value"],
                    "resolved": item.get("resolved"),
                    "source": item["source"],
                    "inspect": item.get("inspect_cmd"),
                }
            )
        else:
            records.append(
                {
                    "config": os.path.basename(item["path"]),
                    "scope": "step",
                    "step": item["step"],
                    "role": item["role"],
                    "workspace_id": item.get("workspace_id", "default"),
                    "path": item["path"],
                    "source": item["source"],
                    "inspect": item.get("inspect_cmd"),
                }
            )
    records.extend(layer_warnings)
    return CommandResult.ok(records)
