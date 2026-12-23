"""Resolve create and fork plans before entering either mutation path."""

import os
from pathlib import Path

from chipcompiler.cli.core.inputs import WorkspaceCreateInput, WorkspaceForkInput
from chipcompiler.cli.core.types import CommandContext
from chipcompiler.cli.project.effective_config import validate_effective
from chipcompiler.cli.project.flow_selection import cli_step_policy, project_flow_plan
from chipcompiler.cli.project.run_prepare import invalid_workspace_name
from chipcompiler.data.flow.plan import PlannedStep
from chipcompiler.data.flow.policy import is_skipped_record
from chipcompiler.data.workspace import load_workspace
from chipcompiler.engine.workspace.derive_plan import plan_derive
from chipcompiler.engine.workspace.derive_range import validate_entry_outputs
from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
from chipcompiler.engine.workspace.provenance import read_upstream_provenance
from chipcompiler.params import parse_cli_overrides
from chipcompiler.project.manifest import load_manifest

from .findings import Checks, finding
from .preflight import project_config, readiness


def _target(
    checks: Checks, ctx: CommandContext, name: str | None, path: Path, *, fork: bool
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
    checks: Checks, ctx: CommandContext, request: WorkspaceCreateInput, path: Path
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
        ctx, cfg, fresh=True, flow_config=flow, cli_overrides=overrides, validate_pdk_contents=False
    ):
        checks.report(
            "config", finding("config.invalid", problem, step=steps[0].name if steps else "")
        )
    readiness(checks, steps, path, cfg=cfg)
    return [s.name for s in steps]


def _fork(
    checks: Checks, ctx: CommandContext, request: WorkspaceForkInput, path: Path
) -> tuple[list[str], list[str]]:
    if ctx.project_state != "manifest" or not ctx.run_id or not request.workspace:
        raise ValueError("A registered source workspace is required.")
    ws = load_workspace(ctx.run_dir, read_only=True)
    if not ws or not ws.flow.steps():
        raise ValueError("Source workspace parameters or flow ledger are missing.")
    records = ws.flow.steps()
    plan = plan_derive(
        ws.directory,
        records,
        reset_from_step=request.from_step or "",
        through_step=request.to_step or "",
        bounded=request.bounded,
        prior_provenance=read_upstream_provenance(ws.directory),
    )
    if plan.mode == "bounded" and plan.reset_steps[0] != records[0]["name"]:
        from chipcompiler.engine.step.chain import iter_workspace_steps

        first = plan.reset_steps[0]
        entry = next(step for record, step in iter_workspace_steps(ws) if record["name"] == first)
        if entry is None:
            raise ValueError(f"Cannot resolve inputs for {first}.")
        try:
            validate_entry_outputs(entry.input.verilog, entry.input.def_, entry.name)
        except WorkspaceLifecycleError as exc:
            checks.report("inputs", finding(exc.code, str(exc), step=entry.name))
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
            fresh=False,
            flow_config=flow,
            validate_pdk_contents=False,
            validate_timing_input=False,
        ):
            checks.report(
                "config", finding("config.invalid", problem, step=steps[0].name if steps else "")
            )
    readiness(checks, steps, path, ws=ws)
    return [*plan.preserved_steps, *plan.reset_steps], list(plan.preserved_steps)


def preview(ctx: CommandContext, request: WorkspaceCreateInput | WorkspaceForkInput) -> dict:
    fork = isinstance(request, WorkspaceForkInput)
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
            steps, kept = _fork(checks, ctx, request, path)
        else:
            steps = _create(checks, ctx, request, path)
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
