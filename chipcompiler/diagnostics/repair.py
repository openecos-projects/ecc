"""Read-only repair plans and guarded execution through the workspace transactions."""

import json
import shlex
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.cli.command_handlers import project_doctor, workspace_fork
from chipcompiler.cli.command_handlers.param_edit import workspace_context
from chipcompiler.cli.command_handlers.project_config import project_reconcile
from chipcompiler.cli.command_handlers.workspace import refresh_workspace
from chipcompiler.cli.core.inputs import (
    ProjectDoctorInput,
    ProjectReconcileInput,
    WorkspaceCheckInput,
    WorkspaceRefreshInput,
)
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.inspection.discovery import get_run_status, read_flow_json
from chipcompiler.cli.project.config import resolve_pdk_root
from chipcompiler.cli.project.run_prepare import invalid_workspace_name
from chipcompiler.data import Workspace, load_workspace
from chipcompiler.data.parameter_schema import validate_schema_type
from chipcompiler.data.step_parameters import is_step_scoped, parse_step_key, step_key
from chipcompiler.data.workspace.config_manifest import modified_derived_configs
from chipcompiler.engine import apply_workspace_parameters
from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
from chipcompiler.params import (
    validate_value,
    workspace_param_step,
    workspace_param_value,
)
from chipcompiler.project.import_journal import read_without_recovery
from chipcompiler.project.manifest import load_manifest
from chipcompiler.project.manifest_write import base_design_from_config, manifest_lock
from chipcompiler.project.runtime_processes import identity_is_live
from chipcompiler.utility import file_digest
from chipcompiler.utility.workspace_lock import owns_workspace_lock, workspace_lock

from .aggregate import aggregate, project_diagnosis
from .model import diagnostic_fingerprint

PROJECT = {"fix_project_doctor", "reconcile_project"}
TIERS = {
    "fix_project_doctor": "auto",
    "reconcile_project": "auto",
    "set_param": "guided",
    "fork_candidate": "guided",
    "refresh_workspace": "guided",
    "rerun_step": "auto",
}


@dataclass
class Plan:
    changes: list[dict[str, Any]] = field(default_factory=list)
    values: dict[str, object] = field(default_factory=dict)
    invalidates: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    command: str = ""
    preflight: dict | None = None


def _parameters(
    ws: Workspace, values: Mapping[str, object], names: list[str], plan: Plan, requested: str
) -> None:
    starts = []
    for key, raw in values.items():
        scope, schema, error = parse_step_key(key)
        if schema and is_step_scoped(schema) and scope is None:
            scope = requested or ("placement" if key.startswith("place.") else "")
            key = step_key(scope, key)
            scope, schema, error = parse_step_key(key)
        if error or schema is None or schema.output_only:
            raise ValueError(error or f"Parameter cannot be set: {key}")
        value, problem = validate_schema_type(raw, schema)
        if problem:
            raise ValueError(problem)
        errors = validate_value(value, schema, str(ws.parameters.data.get("pdk") or "") or None)
        if errors:
            raise ValueError(errors[0])
        restart = workspace_param_step(schema, ws, scope)
        if not restart or restart not in names:
            raise ValueError(f"Parameter {key} is outside this flow")
        before = workspace_param_value(ws, schema, step=scope)
        if value != before:
            if key in plan.values:
                raise ValueError(f"Duplicate candidate parameter {key}")
            starts.append(names.index(restart))
            plan.values[key] = value
            plan.changes.append(
                {
                    "target": schema.param,
                    "scope": "workspace",
                    "before": before,
                    "after": value,
                    **({"step": scope} if scope else {}),
                }
            )
    if starts:
        plan.invalidates = names[min(starts) :]


def _plan(
    ctx: CommandContext, action: str, params: dict, target: str | None, diagnostics: list[dict]
) -> Plan:
    plan = Plan()
    if action in PROJECT:
        plan.changes.extend(
            {"target": d["code"], "scope": "project", "before": d.get("facts"), "after": "repair"}
            for d in diagnostics
        )
        if action == "reconcile_project" and ctx.config:
            manifest = load_manifest(ctx.project_dir)
            expected = base_design_from_config(
                ctx.config, resolve_pdk_root(ctx.config) if ctx.config.pdk_root else ""
            )
            if expected != manifest.base_design:
                plan.changes.append(
                    {
                        "target": "base_design",
                        "scope": "project",
                        "before": manifest.base_design,
                        "after": expected,
                    }
                )
        return plan
    ws = load_workspace(ctx.run_dir, read_only=True)
    if not ws or ctx.manifest_error or not ctx.run_id:
        raise ValueError(ctx.manifest_error or "A registered workspace is required")
    names = [str(s["name"]) for s in ws.flow.steps()]
    requested = params.get("from_step") or params.get("step") or ""
    if requested and requested not in names:
        raise ValueError(f"Unknown step: {requested}")
    if target and (
        invalid_workspace_name(target)
        or (Path(ctx.project_dir) / target).exists()
        or load_manifest(ctx.project_dir).find_workspace(target)
    ):
        raise ValueError(f"Invalid or occupied target workspace: {target}")
    if action == "set_param":
        if not isinstance(params.get("key"), str) or "value" not in params:
            raise ValueError("set_param requires key and value")
        _parameters(ws, {params["key"]: params["value"]}, names, plan, requested)
    elif action == "fork_candidate":
        values = params.get(
            "params", {k: v for k, v in params.items() if k not in {"from_step", "step"}}
        )
        if not requested or not isinstance(values, dict):
            raise ValueError("fork_candidate requires from_step and a parameter object")
        _parameters(ws, values, names, plan, requested)
        if plan.invalidates and names.index(plan.invalidates[0]) < names.index(requested):
            raise ValueError("Candidate changes invalidate a step before from_step")
        plan.invalidates = names[names.index(requested) :]
    elif action == "refresh_workspace":
        plan.invalidates = names
        plan.warnings.extend(
            f"User-modified derived config: {p}" for p in modified_derived_configs(ctx.run_dir)
        )
        for d in diagnostics:
            if d["code"] != "workspace.snapshot_drifted":
                continue
            for change in ("changed_files", "added_files", "removed_files"):
                raw_paths = d["facts"].get(change)
                paths: list[str] = []
                if isinstance(raw_paths, str) and raw_paths:
                    try:
                        decoded = json.loads(raw_paths)
                    except ValueError:
                        decoded = None
                    if isinstance(decoded, list):
                        paths = [str(p) for p in decoded if isinstance(p, str) and p]
                    else:
                        paths = [p for p in raw_paths.split(",") if p]
                elif isinstance(raw_paths, list):
                    paths = [str(p) for p in raw_paths if p]
                for p in paths:
                    plan.changes.append({"target": p, "scope": "workspace", "change": change})
    elif action == "rerun_step":
        if not requested:
            raise ValueError("rerun_step requires step")
        plan.invalidates = names[names.index(requested) :]
        from chipcompiler.cli.project.run_preflight import planned_input_facts
        from chipcompiler.engine.step.chain import iter_workspace_steps

        steps = {record["name"]: step for record, step in iter_workspace_steps(ws)}
        if steps.get(requested) is None:
            raise ValueError(f"Cannot resolve inputs for {requested}")
        inputs, missing = planned_input_facts(
            steps, [requested], {s["name"]: s.get("state") for s in ws.flow.steps()}
        )
        blockers = [
            d
            for d in diagnostics
            if d["severity"] == "blocker"
            and d.get("scope") != "step"
            and d.get("cause_step", requested) == requested
        ]
        plan.preflight = {
            "inputs": inputs,
            "missing_inputs": missing,
            "diagnostics": blockers,
            "ready": not missing and not blockers,
        }
        plan.command = shlex.join(
            [
                "ecc",
                "run",
                "--only",
                requested,
                *(
                    ["--force"]
                    if any(
                        s["name"] == requested and s.get("state") == "Success"
                        for s in ws.flow.steps()
                    )
                    else []
                ),
                "--workspace",
                ctx.run_id,
                "--project",
                ctx.project_dir,
            ]
        )
    if target:
        plan.changes.append(
            {"target": target, "scope": "project", "before": None, "after": {"source": ctx.run_id}}
        )
    return plan


def _execute(
    ctx: CommandContext, request: WorkspaceCheckInput, action: str, target: str | None, plan: Plan
) -> CommandResult:
    if action == "fix_project_doctor":
        return project_doctor.project_doctor(
            ProjectDoctorInput(request.output, request.project, fix=True), ctx
        )
    if action == "reconcile_project":
        return project_reconcile(
            ProjectReconcileInput(request.output, request.project, no_wait=True), ctx
        )
    if target:
        return workspace_fork.fork(
            ctx,
            source_id=ctx.run_id or "",
            source_dir=ctx.run_dir,
            target_id=target,
            from_step=next(iter(plan.invalidates), ""),
            to_step="",
            no_wait=True,
            parameters=plan.values,
        )
    if action == "refresh_workspace":
        return refresh_workspace(
            WorkspaceRefreshInput(request.output, request.project, ctx.run_id or "", no_wait=True),
            ctx,
        )
    if action == "set_param" and plan.values:
        revision = read_engineering_snapshot_from_directory(ctx.run_dir)["workspaceRevision"]
        apply_workspace_parameters(ctx.run_dir, revision, plan.values, ())
    return CommandResult.ok([])


def repair(
    ctx: CommandContext,
    request: WorkspaceCheckInput,
    action: str,
    params: dict,
    expected: str | None,
    target: str | None,
    *,
    apply: bool,
) -> tuple[dict, int]:
    report: dict[str, Any] = dict(
        schema_version=1,
        mode="apply" if apply else "dry_run",
        status="planned",
        action=action,
        tier=TIERS.get(action),
        project=ctx.project_dir,
        workspace=ctx.run_id,
        target_workspace=target,
        fingerprint=None,
        changes=[],
        invalidates_steps=[],
        rerun_from_step=None,
        warnings=[],
    )
    try:
        if action not in TIERS or not isinstance(params, dict):
            raise ValueError("Unknown action or invalid params object")
        allowed = {
            "set_param": {"key", "value", "step", "from_step", "prefer_fork"},
            "rerun_step": {"step", "from_step"},
        }
        if action != "fork_candidate" and (extra := params.keys() - allowed.get(action, set())):
            raise ValueError(f"Unexpected parameters for {action}: {', '.join(sorted(extra))}")
        if "prefer_fork" in params and not isinstance(params["prefer_fork"], bool):
            raise ValueError("prefer_fork requires a boolean")
        if (action == "fork_candidate" or params.get("prefer_fork")) and not target:
            raise ValueError("A target workspace is required for a candidate")
        if target and action not in {"fork_candidate", "set_param"}:
            raise ValueError("This action does not accept a target workspace")
        with ExitStack() as locks:
            with read_without_recovery():
                if apply:
                    locks.enter_context(
                        manifest_lock(ctx.project_dir, blocking=False, transaction=True)
                    )
                    from chipcompiler.cli.core.invocation import build_context

                    ctx = build_context(request)
                manifest = load_manifest(ctx.project_dir, blocking=False)
                if action not in PROJECT and (
                    ctx.manifest_error or not ctx.run_id or not manifest.find_workspace(ctx.run_id)
                ):
                    raise ValueError(ctx.manifest_error or "A registered workspace is required")
                if apply:
                    paths = (
                        {Path(e.workspace_path) for e in manifest.workspaces}
                        if action in PROJECT
                        else {Path(ctx.run_dir)}
                    )
                    if action in PROJECT:
                        from chipcompiler.project.consistency import find_inconsistencies

                        paths.update(Path(i.workspace_path) for i in find_inconsistencies(manifest))
                    for path in sorted(paths):
                        if owns_workspace_lock(path):
                            raise BlockingIOError("Workspace lock is held")
                        locks.enter_context(workspace_lock(path, blocking=False))
                        flow = read_flow_json(str(path))
                        if isinstance(flow, dict) and get_run_status(flow) == "ongoing":
                            raise BlockingIOError(f"Workspace {path} is running")
                    entries = load_manifest(ctx.project_dir, blocking=False).raw.get(
                        "runtime_processes", {}
                    )
                    if any(
                        identity_is_live(entry)
                        for name, entry in entries.items()
                        if action in PROJECT or name == ctx.run_id
                    ):
                        raise BlockingIOError("Workspace is running")
                diagnostics = (
                    project_diagnosis(ctx, None)
                    if action in PROJECT
                    else aggregate(ctx, locked=apply)
                )["diagnostics"]
                state = (
                    None
                    if action in PROJECT
                    else read_engineering_snapshot_from_directory(ctx.run_dir)["workspaceRevision"]
                )
                fp = diagnostic_fingerprint(
                    ctx.project_dir,
                    ctx.run_id,
                    state,
                    manifest.raw,
                    file_digest(Path(ctx.project_dir) / "ecc.toml"),
                    file_digest(Path(ctx.run_dir) / "home/params.toml")
                    if action not in PROJECT
                    else None,
                    [d["fingerprint"] for d in diagnostics],
                )
                report.update(fingerprint=fp, diagnostics=diagnostics)
                if expected is not None and expected != fp:
                    report.update(status="rejected", error="stale_repair_plan")
                    return report, 1
                plan = _plan(ctx, action, params, target, diagnostics)
            report.update(
                changes=plan.changes,
                invalidates_steps=plan.invalidates,
                rerun_from_step=next(iter(plan.invalidates), None),
                warnings=plan.warnings,
            )
            if plan.command:
                report["command"] = plan.command
                report["rerun_preflight"] = plan.preflight
            if not apply:
                return report, 0
            result = _execute(ctx, request, action, target, plan)
            report["results"] = list(result.records)
            if result.exit_code:
                error = (
                    "workspace_busy"
                    if result.exit_code == 20
                    else next((r["error"] for r in result.records if "error" in r), "repair_failed")
                )
                report.update(
                    status="rejected" if result.exit_code == 20 else "failed", error=error
                )
                return report, result.exit_code
            noop = action in {"set_param", "fix_project_doctor"} and not plan.changes
            if action == "reconcile_project":
                noop = any(r.get("status") == "consistent" for r in result.records)
            report["status"] = "already_applied" if noop else "applied"
            with read_without_recovery():
                verify_ctx = (
                    workspace_context(ctx, target, str(Path(ctx.project_dir) / target))
                    if target
                    else ctx
                )
                after = (
                    project_diagnosis(verify_ctx, None)
                    if action in PROJECT
                    else aggregate(verify_ctx, locked=not target)
                )["diagnostics"]
            remaining = (
                len(after) if action in PROJECT else sum(d["severity"] == "blocker" for d in after)
            )
            original = next(
                (d for d in diagnostics if d["severity"] == "blocker" or action in PROJECT), None
            )
            resolved = (
                all(d["fingerprint"] != original["fingerprint"] for d in after)
                if original
                else remaining == 0
            )
            report["verification"] = {
                "blocker_resolved": resolved,
                "remaining_blockers": remaining,
                "diagnostics": after,
            }
            return report, 0
    except BlockingIOError as exc:
        report.update(status="rejected", error="workspace_busy", reason=str(exc))
        return report, 20
    except (OSError, ValueError, RuntimeError) as exc:
        report.update(
            status="rejected", error=getattr(exc, "code", "invalid_repair_plan"), reason=str(exc)
        )
        return report, 1
