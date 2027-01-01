"""Read-only repair plans and guarded execution through the workspace transactions."""

import json
import shlex
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.analysis.qor.context import fixed_outline
from chipcompiler.data.config_params.capabilities import native_support
from chipcompiler.data.config_params.sizer import is_model_input
from chipcompiler.data.flow.status import get_run_status, read_flow_json
from chipcompiler.data.parameter_schema import validate_schema_type
from chipcompiler.data.step_parameters import is_step_scoped, parse_step_key, step_key
from chipcompiler.data.workspace.config_manifest import modified_derived_configs
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.names import invalid_workspace_name
from chipcompiler.data.workspace.sizer import check_workspace_rc
from chipcompiler.diagnostics.core.model import diagnostic_fingerprint
from chipcompiler.params import (
    validate_value,
    workspace_param_step,
    workspace_param_value,
)
from chipcompiler.project.config import resolve_pdk_root
from chipcompiler.project.inputs.plan import planned_input_facts
from chipcompiler.project.records.import_journal import read_without_recovery
from chipcompiler.project.records.locking import manifest_lock
from chipcompiler.project.records.manifest import base_design_from_config, load_manifest
from chipcompiler.project.runtime_processes import identity_is_live
from chipcompiler.storage.workspace import load_workspace
from chipcompiler.utility import file_digest
from chipcompiler.utility.workspace_lock import owns_workspace_lock, workspace_lock

from .aggregate import aggregate, project_diagnosis
from .ports import Context, Inspection, MutationResult, RepairOperations, WorkspaceContext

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
    edits = []
    for key, raw in values.items():
        scope, schema, error = parse_step_key(key)
        if schema and is_step_scoped(schema) and scope is None:
            scope = requested or ("placement" if key.startswith("place.") else "")
            key = step_key(scope, key)
            scope, schema, error = parse_step_key(key)
        if error or schema is None or schema.output_only:
            raise ValueError(error or f"Parameter cannot be set: {key}")
        if native_support(schema) == "unsupported":
            raise ValueError(f"Unsupported native parameter: {key}")
        if is_model_input(schema):
            raise ValueError(f"Edit calibrated model inputs in the workspace configuration: {key}")
        if schema.param == "floorplan.core_util" and (
            fixed_outline(Path(ws.directory), ws.parameters.data) is not False
        ):
            raise ValueError("Core utilization cannot change a fixed or unknown outline")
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
            edits.append((schema, value))
            plan.changes.append(
                {
                    "target": schema.param,
                    "scope": "workspace",
                    "before": before,
                    "after": value,
                    **({"step": scope} if scope else {}),
                }
            )
    check_workspace_rc(ws.config.get("optimization"), edits, require_active=True)
    if starts:
        plan.invalidates = names[min(starts) :]


def _plan(
    ctx: WorkspaceContext,
    action: str,
    params: dict,
    target: str | None,
    diagnostics: list[dict],
    inspection: Inspection,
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
        if "params" in params and params.keys() - {"params", "from_step", "step"}:
            raise ValueError("Use either nested or flat candidate parameters")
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

        steps = {record["name"]: step for record, step in inspection.steps(ws)}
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
    ctx: Context, operations: RepairOperations[Context], action: str, target: str | None, plan: Plan
) -> MutationResult | None:
    if action == "fix_project_doctor":
        return operations.doctor(ctx)
    if action == "reconcile_project":
        return operations.reconcile(ctx)
    if target:
        return operations.fork(ctx, target, next(iter(plan.invalidates), ""), plan.values)
    if action == "refresh_workspace":
        return operations.refresh(ctx)
    if action == "set_param" and plan.values:
        revision = operations.revision(ctx.run_dir)
        operations.apply_parameters(ctx.run_dir, revision, plan.values, ())
    return None


def repair(
    ctx: Context,
    action: str,
    params: dict,
    expected: str | None,
    target: str | None,
    *,
    apply: bool,
    inspection: Inspection,
    operations: RepairOperations[Context],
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
                    ctx = operations.rebuild_context()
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
                    else aggregate(ctx, inspection=inspection, locked=apply)
                )["diagnostics"]
                state = None if action in PROJECT else operations.revision(ctx.run_dir)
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
                plan = _plan(ctx, action, params, target, diagnostics, inspection)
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
            result = _execute(ctx, operations, action, target, plan)
            report["results"] = list(result.records) if result is not None else []
            if result is not None and result.exit_code:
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
                noop = any(r.get("status") == "consistent" for r in report["results"])
            report["status"] = "already_applied" if noop else "applied"
            with read_without_recovery():
                verify_ctx = (
                    operations.workspace_context(ctx, target, str(Path(ctx.project_dir) / target))
                    if target
                    else ctx
                )
                after = (
                    project_diagnosis(verify_ctx, None)
                    if action in PROJECT
                    else aggregate(verify_ctx, inspection=inspection, locked=not target)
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
