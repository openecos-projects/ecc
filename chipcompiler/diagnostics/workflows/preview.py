"""Resolve create and fork plans before entering either mutation path."""

import os
from pathlib import Path

from chipcompiler.data.flow.plan import PlannedStep
from chipcompiler.data.flow.policy import is_skipped_record
from chipcompiler.data.types import LEC_STEP_TOOLS
from chipcompiler.data.workspace.derive import plan_derive
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.names import invalid_workspace_name
from chipcompiler.data.workspace.provenance import read_upstream_provenance
from chipcompiler.diagnostics.core.findings import Checks, finding
from chipcompiler.params import parse_cli_overrides
from chipcompiler.project.config.checks import (
    ProjectValidator,
    project_emir_remediation,
    validate_effective,
)
from chipcompiler.project.flow.selection import cli_step_policy, project_flow_plan
from chipcompiler.project.records.manifest import load_manifest
from chipcompiler.storage.artifacts.retained import (
    validate_retained_lineage,
    validate_source_entry,
    verify_retained_outputs,
)
from chipcompiler.storage.workspace import load_workspace

from .ports import CreateRequest, ForkRequest, Inspection, WorkspaceContext
from .preflight import project_config, readiness


def _target(
    checks: Checks, ctx: WorkspaceContext, name: str | None, path: Path, *, fork: bool
) -> None:
    if not name or invalid_workspace_name(name):
        checks.report("plan", finding("invalid_workspace", f"Invalid workspace ID {name!r}."))
    if path.parent.resolve() != Path(ctx.project_dir).resolve():
        checks.report("plan", finding("workspace_path_outside_standard_parent", str(path)))
    if not path.parent.is_dir() or not os.access(path.parent, os.W_OK | os.X_OK):
        checks.report("plan", finding("workspace_not_writable", str(path.parent)))
    if os.path.lexists(path):
        checks.report("plan", finding("run_exists", f"Target already exists: {path}"))
    if ctx.project_state == "manifest":
        for entry in load_manifest(ctx.project_dir).workspaces:
            if entry.workspace_id == name:
                conflict = fork or Path(entry.workspace_path) != path
                checks.report(
                    "plan",
                    finding(
                        "workspace_id_conflict" if conflict else "workspace_registered",
                        f"{name} is registered at {entry.workspace_path}.",
                        severity="blocker" if conflict else "warning",
                    ),
                )
            elif Path(entry.workspace_path) == path:
                checks.report(
                    "plan",
                    finding("workspace_path_conflict", f"{path} belongs to {entry.workspace_id}."),
                )


def _create(
    checks: Checks,
    ctx: WorkspaceContext,
    request: CreateRequest,
    path: Path,
    inspection: Inspection,
    validator: ProjectValidator,
) -> list[str]:
    cfg, flow = project_config(ctx)
    if cfg is None:
        raise ValueError("Missing project configuration.")
    if bool(request.from_step) != bool(request.to_step):
        checks.report("plan", finding("flow_range_requires_pair", "Specify both --from and --to."))
        return []
    if request.preset:
        if request.from_step:
            checks.report(
                "plan",
                finding("selector_conflict", "A preset and a range select different targets."),
            )
            return []
        from chipcompiler.data.workspace.config import FLOW_POLICY_KEYS

        cfg.flow_preset = request.preset
        flow = {k: v for k, v in (flow or {}).items() if k in FLOW_POLICY_KEYS}
    flow = cli_step_policy(cfg, flow, request.skip, request.insert)
    if request.from_step:
        flow = {**(flow or {}), "start_step": request.from_step, "end_step": request.to_step}
    overrides, errors = parse_cli_overrides(list(request.param_set), cfg.pdk_name or None)
    for error in errors:
        checks.report("config", finding("invalid_parameter", error))
    plan = project_flow_plan(cfg, flow)
    steps = [s for s in plan.steps if s.enabled] if plan else []
    for problem in validate_effective(
        ctx,
        cfg,
        validate_project_config=validator,
        fresh=True,
        flow_config=flow,
        cli_overrides=overrides,
        validate_pdk_contents=False,
    ):
        checks.report(
            "config", finding("config.invalid", problem, step=steps[0].name if steps else "")
        )
    enabled = [s.name for s in steps]
    if problem := project_emir_remediation(enabled, cfg, overrides):
        checks.report("config", finding("config-emir", problem, step="emir"))
    readiness(checks, steps, path, run=inspection.resources, cfg=cfg)
    return enabled


def _fork(
    checks: Checks,
    ctx: WorkspaceContext,
    request: ForkRequest,
    path: Path,
    inspection: Inspection,
    validator: ProjectValidator,
) -> tuple[list[str], list[str]]:
    if ctx.project_state != "manifest" or not ctx.run_id or not request.workspace:
        raise ValueError("A registered source workspace is required.")
    ws = load_workspace(ctx.run_dir, read_only=True)
    if not ws or not ws.flow.steps():
        raise ValueError("Source workspace parameters or flow ledger are missing.")
    records = ws.flow.steps()
    prior = read_upstream_provenance(ws.directory)
    plan = plan_derive(
        ws.directory,
        records,
        reset_from_step=request.from_step or "",
        through_step=request.to_step or "",
        bounded=request.bounded,
        prior_provenance=prior,
    )
    outputs = validate_retained_lineage(ws.directory, records, plan, prior)
    try:
        if plan.mode != "full_reset" or records[0]["tool"] in LEC_STEP_TOOLS:
            validate_source_entry(ws, plan, inspection.steps(ws))
    except WorkspaceLifecycleError as exc:
        checks.report("inputs", finding(exc.code, str(exc), step=plan.reset_steps[0]))
    else:
        verify_retained_outputs(ws.directory, outputs)
    # Only preserved skips survive the fork. Every reset step runs again.
    steps = [
        PlannedStep(r["name"], r["tool"], enabled=True, optional=False)
        for r in records
        if r["name"] in plan.reset_steps
        or (r["name"] in plan.preserved_steps and not is_skipped_record(r))
    ]
    cfg, flow = project_config(ctx)
    if cfg is not None:
        for problem in validate_effective(
            ctx,
            cfg,
            validate_project_config=validator,
            fresh=False,
            flow_config=flow,
            validate_pdk_contents=False,
            validate_timing_input=False,
        ):
            checks.report(
                "config", finding("config.invalid", problem, step=steps[0].name if steps else "")
            )
    readiness(checks, steps, path, run=inspection.resources, ws=ws)
    return [*plan.preserved_steps, *plan.reset_steps], list(plan.preserved_steps)


def preview(
    ctx: WorkspaceContext,
    request: CreateRequest | ForkRequest,
    *,
    inspection: Inspection,
    validator: ProjectValidator,
) -> dict:
    fork = isinstance(request, ForkRequest)
    name = request.target_workspace if fork else ctx.run_id or request.workspace
    path = (
        Path(ctx.project_dir) / (name or "")
        if fork
        else Path(request.path).expanduser().resolve()
        if request.path
        else Path(ctx.run_dir)
    )
    checks = Checks()
    steps, kept = [], []
    try:
        _target(checks, ctx, name, path, fork=fork)
        if ctx.manifest_error:
            checks.report("plan", finding(ctx.manifest_error.partition(":")[0], ctx.manifest_error))
        elif fork:
            steps, kept = _fork(checks, ctx, request, path, inspection, validator)
        else:
            steps = _create(checks, ctx, request, path, inspection, validator)
    except (OSError, ValueError, WorkspaceLifecycleError) as exc:
        checks.report("plan", finding(getattr(exc, "code", "plan.invalid"), str(exc)))
    return {
        "schema_version": 1,
        "dry_run": True,
        "operation": "workspace.fork" if fork else "workspace.create",
        "ready": not any(d["severity"] == "blocker" for d in checks.diagnostics),
        "project": ctx.project_dir,
        "workspace_id": name,
        "workspace_path": str(path),
        "plan": {
            "steps": steps,
            "kept_steps": kept,
            "rerun_steps": [n for n in steps if fork and n not in kept],
        },
        "diagnostics": checks.diagnostics,
    }
