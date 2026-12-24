"""Inspect the committed workspace and its resolved execution chain."""

import fcntl
import os
from collections.abc import Sequence
from pathlib import Path

from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.project import effective_config
from chipcompiler.cli.project import run_preflight as run
from chipcompiler.cli.project.config import ProjectConfig
from chipcompiler.cli.project.design_inputs import required_inputs_for_step
from chipcompiler.data.flow.plan import PlannedStep
from chipcompiler.data.flow.policy import FlowInputStepError, is_skipped_record
from chipcompiler.data.types import ToolName
from chipcompiler.data.workspace import Workspace, WorkspaceStep, load_workspace
from chipcompiler.engine.step.chain import iter_workspace_steps

from .findings import Checks, finding
from .model import make_action
from .snapshot import check_snapshot


def project_config(ctx: CommandContext) -> tuple[ProjectConfig | None, dict | None]:
    if ctx.config_error:
        raise ValueError(ctx.config_error)
    if ctx.project_state != "manifest":
        return ctx.config, None
    result = effective_config.resolve_effective_config(ctx, ctx.run_id, ctx.config)
    if isinstance(result, CommandResult):
        raise ValueError(result.records[0].get("reason", "Invalid project configuration"))
    return result[:2]


def readiness(
    checks: Checks,
    steps: Sequence[PlannedStep | WorkspaceStep],
    path: Path,
    *,
    ws: Workspace | None = None,
    cfg: ProjectConfig | None = None,
) -> None:
    """Validate each resource once, attributing it to its first consumer."""
    names = [step.name for step in steps]
    if not names:
        return
    first = names[0]
    path_problem = run.whitespace_path_problem(None, None, str(path), selected_steps=steps)
    if path_problem:
        step = next(s.name for s in steps if s.tool == ToolName.SIZER.value)
        checks.report("plan", finding("workspace_path_whitespace", path_problem, step=step))
    seen_tools = set()
    for step in steps:
        if step.tool not in seen_tools:
            seen_tools.add(step.tool)
            _issues(checks, "tools", run.tool_issues([step], static=True), step.name)
        if ws:
            _issues(checks, "config", run.config_issues(ws, [step]), step.name)

    issues = (
        run.pdk_issues(ws.pdk, names, rcx_config_path=ws.config.get("rcx"))
        if ws
        else run.pdk_issues_for_config(cfg, names)
    )
    if not issues:
        checks.add("pdk", "pdk", "pass", "Selected PDK resources are available.", first)
    for issue in issues:
        step = next((n for n in names if n in run.pdk_consumers(issue["component"])), first)
        _issues(checks, "pdk", [issue], step)


def _issues(checks: Checks, category: str, issues: list[dict], step: str) -> None:
    if not issues:
        checks.add(category, category, "pass", f"{category} available for {step}.", step)
    for issue in issues:
        checks.report(
            category,
            finding(
                issue["component"],
                issue["remediation"],
                step=step,
                facts={"detail": issue["detail"]},
                actions=[make_action("check_config", issue["remediation"])],
            ),
        )


def _inputs(checks: Checks, ws: Workspace, steps: list[WorkspaceStep], states: dict) -> None:
    names = [step.name for step in steps]
    facts, _ = run.planned_input_facts({s.name: s for s in steps}, names, states)
    if facts:
        entry = facts[0]["inputs"]
        paths = {
            "rtl": ws.design.input_filelist or ws.design.origin_verilog,
            "netlist": ws.design.origin_verilog,
            "def": ws.design.origin_def,
            "golden_netlist": ws.design.golden_verilog,
            "spef": ws.pdk.spef,
        }
        for role in required_inputs_for_step(names[0]):
            key = "verilog" if role in {"rtl", "netlist"} else role
            path = paths[role]
            entry[key] = {
                "path": str(path or ws.directory / "origin"),
                "exists": bool(path and path.is_file()),
            }
        filelist = ws.design.input_filelist
        if names[0] == "synthesis" and filelist and filelist.is_file():
            from chipcompiler.utility.filelist import validate_filelist

            _, missing = validate_filelist(str(filelist))
            for member in missing:
                member_path = (filelist.parent / member).resolve()
                checks.report(
                    "inputs",
                    finding(
                        "step.input_missing",
                        f"Frozen RTL is missing: {member_path}",
                        step="synthesis",
                        facts={"input": "rtl", "path": str(member_path)},
                        actions=[make_action("provide_input", "Restore frozen RTL")],
                    ),
                )
    for fact in facts:
        name = fact["step"]
        for key, value in fact["inputs"].items():
            path = value["path"]
            producer = value.get("producer")
            if value["exists"]:
                checks.add("inputs", key, "pass", path, name)
            elif producer and value["producer_state"] not in {"success", "invalid"}:
                checks.add(
                    "inputs", key, "pending_upstream", f"{producer} will produce {path}", name
                )
            else:
                code = "step.input_missing"
                if producer:
                    code = (
                        "step.upstream_invalid"
                        if value["producer_state"] == "invalid"
                        else "step.upstream_artifact_missing"
                    )
                record = finding(
                    code,
                    f"{name} requires missing {key}: {path}",
                    step=producer or name,
                    facts={"input": key, "path": path},
                    actions=[
                        make_action("rerun_producer", f"Rerun {producer}", rerun_from_step=producer)
                        if producer
                        else make_action("provide_input", f"Provide {key}")
                    ],
                )
                record["blocked_steps"] = [name]
                checks.report("inputs", record)


def _lock_check(checks: Checks, path: Path, first: str, ctx: CommandContext) -> None:
    lock = path.with_name(path.name + ".lock")
    try:
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        pass
    except BlockingIOError:
        from chipcompiler.project.manifest import load_manifest

        facts = {"status": "locked"}
        if ctx.project_state == "manifest":
            owner = (
                load_manifest(ctx.project_dir).raw.get("runtime_processes", {}).get(ctx.run_id, {})
            )
            if owner.get("pid"):
                facts["pid"] = owner["pid"]
        checks.report(
            "plan", finding("workspace_busy", "Workspace lock is held.", step=first, facts=facts)
        )
        return
    checks.add("plan", "workspace.lock", "pass", "No workspace lock contention.", first)


def workspace_check(ctx: CommandContext, mode: str = "fast", *, locked: bool = False) -> dict:
    checks = Checks()
    path, project = Path(ctx.run_dir), Path(ctx.project_dir)
    name = ctx.run_id or path.name
    names = []
    try:
        if ctx.manifest_error:
            raise ValueError(ctx.manifest_error)
        ws = load_workspace(path, read_only=True)
        if ws is None or not ws.flow.steps():
            raise ValueError("Workspace parameters or flow plan are missing.")
        states = {s["name"]: s.get("state") for s in ws.flow.steps() if not is_skipped_record(s)}
        names = list(states)
        steps = []
        for record, step in iter_workspace_steps(ws):
            if record["name"] not in states:
                continue
            if step is None:
                raise ValueError(f"Cannot resolve inputs for {record['name']}.")
            steps.append(step)
        first = names[0] if names else ""
        checks.add("plan", "flow", "pass", f"{len(steps)} enabled steps.", first)
        if not os.access(path, os.W_OK | os.X_OK):
            checks.report("plan", finding("workspace_not_writable", str(path), step=first))
        else:
            checks.add("plan", "workspace.writable", "pass", "Workspace is writable.", first)
        if not locked:
            _lock_check(checks, path, first, ctx)
        _inputs(checks, ws, steps, states)
        readiness(checks, steps, path, ws=ws)
        cfg, _ = project_config(ctx)
        check_snapshot(checks, cfg, project, path, name, first)
        if mode == "deep":
            from .semantics import check_hierarchy

            if "synthesis" in states:
                check_hierarchy(checks, ws)
            else:
                checks.add("semantics", "synthesis.hierarchy", "unverified", "No synthesis step.")
            if ws.pdk.sdc:
                checks.add(
                    "semantics", "sdc", "unverified", "Dynamic timing constraints require STA."
                )
    except (OSError, ValueError, KeyError, FlowInputStepError) as exc:
        checks.report(
            "plan", finding("workspace.invalid", str(exc), step=names[0] if names else "")
        )
    blocked = [d for d in checks.diagnostics if d["severity"] == "blocker"]
    earliest = next((n for n in names if any(d.get("cause_step") == n for d in blocked)), None)
    return {
        "schema_version": 1,
        "project": str(project),
        "workspace": str(path),
        "workspace_id": name,
        "mode": mode,
        "status": "blocked" if blocked else "warning" if checks.diagnostics else "ready",
        "earliest_blocked_step": earliest,
        "checks": checks.items,
        "diagnostics": checks.diagnostics,
    }
