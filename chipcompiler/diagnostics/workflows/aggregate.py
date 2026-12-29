"""Combine persisted reports with current workspace and project findings."""

import shlex
from pathlib import Path

from chipcompiler.analysis.diagnostics.causes import recognize_cause
from chipcompiler.analysis.diagnostics.evidence import checklist_items, item_blocked
from chipcompiler.analysis.diagnostics.failure import checklist_gate_failure
from chipcompiler.analysis.diagnostics.fields import failure_fields
from chipcompiler.analysis.diagnostics.utilization import overflow_cause
from chipcompiler.analysis.diagnostics.workspace import diagnose_workspace, load_json
from chipcompiler.data.flow.document import STEP_RESULTS_DIGEST_FIELD
from chipcompiler.data.step.directories import recorded_step_directory
from chipcompiler.diagnostics.core.findings import finding
from chipcompiler.diagnostics.core.model import DiagnosticEvidence, DiagnosticRecord, make_action
from chipcompiler.diagnostics.core.parallel import checker_roots
from chipcompiler.diagnostics.core.ranking import rank_diagnostics
from chipcompiler.project.consistency import REFRESH_STAGING, find_inconsistencies
from chipcompiler.project.records.manifest import load_manifest
from chipcompiler.storage.ledger.results import apply_step_results
from chipcompiler.utility.tool_log import leveled_lines

from .ports import Inspection, WorkspaceContext
from .preflight import workspace_check


def _prerequisite(step: dict) -> str | None:
    checklist = step.get("checklist_status") or step.get("checklist") or {}
    items = checklist.get("failed_items", []) if isinstance(checklist, dict) else []
    return next(
        (
            item.removeprefix("prerequisite:")
            for item in items
            if isinstance(item, str) and item.startswith("prerequisite:")
        ),
        None,
    )


def _gate_failure(step: dict, previous: dict[str, dict], workspace: Path) -> dict:
    stored = step.get("failure")
    failure = stored if isinstance(stored, dict) else {}
    cause = _prerequisite(step)
    if not cause or (failure and failure.get("kind") != "gate_blocked"):
        return failure
    # Older ledgers record a prerequisite link on the blocked consumer.
    # Follow those links through earlier records to the original checklist.
    seen = set()
    while cause in previous and cause not in seen:
        seen.add(cause)
        parent = _prerequisite(previous[cause])
        if not parent:
            break
        cause = parent
    if failure.get("cause_step") == cause and failure.get("code"):
        return failure
    return dict(
        checklist_gate_failure(
            previous.get(cause, {"name": cause}), blocked_step=step["name"], workspace_dir=workspace
        )
    )


def _enrich_unclassified(step: dict, failure: dict, workspace: Path) -> dict:
    if not failure:
        return failure
    if failure.get("kind") in {"cancelled", "interrupted", "gate_blocked", "tool_crash"}:
        return failure
    name = str(step.get("name") or "")
    if not name:
        return failure
    evidence = failure.get("evidence")
    lines = [
        str(line["text"])
        for line in (evidence if isinstance(evidence, list) else [])
        if isinstance(line, dict) and isinstance(line.get("text"), str)
    ]
    message = "\n".join(str(failure.get(key) or "") for key in ("message", "summary"))
    if code := failure.get("code"):
        cause = overflow_cause(
            name, "\n".join([message, *lines]), workspace, code=code, prior=failure.get("facts")
        )
    else:
        directory = recorded_step_directory(step) if step.get("directory") else None
        cause = recognize_cause(
            message,
            lines,
            list(leveled_lines(lines)),
            step_name=name,
            workspace_dir=workspace,
            step_dir=workspace / directory if directory else None,
            resource_observation=step.get("resource_observation"),
        )
    if cause is None:
        return failure
    enriched = dict(failure)
    enriched["code"] = cause.code
    enriched["confidence"] = cause.confidence
    if cause.kind is not None:
        enriched["kind"] = cause.kind.value
    if cause.facts:
        enriched["facts"] = cause.facts
    if cause.actions:
        enriched["actions"] = cause.actions
        if restart := cause.actions[0].get("rerun_from_step"):
            enriched["recovery_start_step"] = restart
    if cause.hint:
        enriched["hint"] = cause.hint
    return enriched


def _persisted(
    steps: list[dict], failed_steps: list[str], workspace: Path
) -> list[DiagnosticRecord]:
    records = []
    previous = {}
    for step in steps:
        name = step.get("name", "")
        failure = _gate_failure(step, previous, workspace)
        previous[name] = step
        if failure or name in failed_steps:
            cause = failure.get("cause_step") or name
            code = failure.get("code") or f"step.{failure.get('kind', 'failed')}"
            record = finding(
                code,
                failure.get("summary") or f"{name} failed.",
                scope="step",
                step=cause,
                facts=failure.get("facts"),
                actions=failure.get("actions"),
            )
            for key in (
                "confidence",
                "recovery_start_step",
                "blocked_steps",
                "affected_steps",
                "substage",
            ):
                if key in failure:
                    record[key] = failure[key]
            record["evidence"] = [
                DiagnosticEvidence(
                    type="log",
                    artifact_ref=str(failure.get("log") or f"step://{name}/log"),
                    text=line["text"],
                    line=line["line"],
                    level=line["level"],
                    trust="tool_output",
                )
                for line in failure.get("evidence", [])
                if isinstance(line, dict) and {"line", "level", "text"} <= line.keys()
            ]
            if cause != name:
                record["blocked_steps"] = list(
                    dict.fromkeys([*record.get("blocked_steps", []), name])
                )
            records.append(record)
        for notice in step.get("notices", []):
            if isinstance(notice, dict) and notice.get("code") and notice.get("level") != "info":
                records.append(
                    finding(
                        notice["code"],
                        notice.get("message") or notice["code"],
                        scope="step",
                        severity="notice",
                        step=name,
                        facts=notice.get("values"),
                    )
                )
    return records


def _project_records(ctx: WorkspaceContext) -> list[DiagnosticRecord]:
    if ctx.project_state != "manifest":
        return []
    records = []
    for issue in find_inconsistencies(load_manifest(ctx.project_dir)):
        command = (
            ["ecc", "project", "reconcile"]
            if issue.check == REFRESH_STAGING
            else ["ecc", "project", "doctor", "--fix"]
        )
        records.append(
            finding(
                "project." + issue.check,
                issue.detail,
                scope="project",
                severity="warning",
                facts={"workspace_id": issue.workspace_id, "path": issue.workspace_path},
                actions=[
                    make_action(
                        command[2],
                        "Inspect project registration",
                        cli_command=shlex.join([*command, "--project", ctx.project_dir]),
                    )
                ],
            )
        )
    return records


def aggregate(
    ctx: WorkspaceContext,
    bundle: Path | None = None,
    *,
    inspection: Inspection,
    locked: bool = False,
) -> dict:
    project, workspace = Path(ctx.project_dir), Path(ctx.run_dir)
    result = diagnose_workspace(project, ctx.run_id or workspace.name, workspace)
    preflight = workspace_check(ctx, inspection=inspection, locked=locked)
    flow = load_json(workspace / "home/flow.json", {})
    flow = flow if isinstance(flow, dict) else {}
    apply_step_results(flow, workspace, digest_field=STEP_RESULTS_DIGEST_FIELD)
    steps = [s for s in flow.get("steps", []) if isinstance(s, dict)]
    # Project the same enriched record into the flow summary and ranked diagnostics.
    summaries = {item["step"]: item for item in result["flow"]["failures"]}
    for step in steps:
        if isinstance(step.get("failure"), dict):
            step["failure"] = _enrich_unclassified(step, step["failure"], workspace)
            if step.get("name") in summaries:
                summaries[step["name"]].update(failure_fields(step, json_output=False))
    records = _persisted(steps, result["flow"]["failed_steps"], workspace)
    covered = {r.get("facts", {}).get("item") for r in records}
    step_states = {str(s.get("name", "")): str(s.get("state", "")).lower() for s in steps}
    failed_steps_in_records = {
        r.get("cause_step") for r in records if r.get("scope") == "step" and r.get("cause_step")
    }
    checklist = load_json(workspace / "home/checklist.json", {})
    for item in checklist_items(checklist if isinstance(checklist, dict) else {}):
        if item_blocked(item) and item.get("id") not in covered:
            from chipcompiler.analysis.diagnostics.context import StepDiagnosticContext
            from chipcompiler.analysis.diagnostics.signoff import signoff

            name = str(item.get("step", ""))
            if name and step_states.get(name) in {"unstart", "skipped"}:
                continue
            if name in {"drc", "lvs", "sta"} and item.get("state") == "failed":
                context = StepDiagnosticContext(name, "", [], [], [], checklist_items=[item])
                if cause := signoff(name, context):
                    records.append(
                        finding(
                            cause.code,
                            cause.hint,
                            step=name,
                            scope="step",
                            facts=cause.facts,
                            actions=cause.actions,
                        )
                    )
                    continue
            if name and name in failed_steps_in_records and item.get("owner") != "qor":
                continue
            records.append(
                finding(
                    "checklist.blocked",
                    f"Checklist item {item.get('id')} is blocked.",
                    step=item.get("step", ""),
                    facts={"item": item.get("id")},
                    actions=[
                        make_action(
                            "inspect_checklist",
                            "Inspect checklist",
                            cli_command="ecc report checklist",
                        )
                    ],
                )
            )
        elif (
            item.get("state") == "failed"
            and item.get("id") not in covered
            and step_states.get(str(item.get("step", ""))) not in {"unstart", "skipped"}
        ):
            title = str(item.get("title") or item.get("id") or "checklist item")
            detail = str(item.get("summary") or "").strip()
            summary = (
                f"{title}: {detail}"
                if detail
                else f"Checklist item {item.get('id')} needs attention."
            )
            records.append(
                finding(
                    "checklist.attention",
                    summary,
                    scope="step",
                    severity="warning",
                    step=str(item.get("step", "")),
                    facts={"item": item.get("id")},
                    actions=[
                        make_action(
                            "inspect_checklist",
                            "Inspect checklist",
                            cli_command="ecc report checklist",
                        )
                    ],
                )
            )
    records.extend(preflight["diagnostics"])
    records.extend(_project_records(ctx))
    result["preflight"] = preflight
    _summarize(result, checker_roots(records))
    if bundle is not None:
        from .bundle import write_bundle

        write_bundle(bundle, result, steps)
    return result


def project_diagnosis(ctx: WorkspaceContext, bundle: Path | None) -> dict:
    """Project-wide findings when no single workspace has been selected."""
    result = {"project": ctx.project_dir, "workspace": None, "next_actions": []}
    records = _project_records(ctx)
    _summarize(result, records)
    result["status"] = "warning" if records else "ready"
    if bundle is not None:
        from .bundle import write_bundle

        write_bundle(bundle, result, [])
    return result


def _summarize(result: dict, records: list[DiagnosticRecord]) -> None:
    unique: dict[tuple, DiagnosticRecord] = {}
    for record in records:
        key = (record["fingerprint"],)
        if key in unique:
            for field in ("blocked_steps", "affected_steps"):
                merged = dict.fromkeys(unique[key].get(field, []) + record.get(field, []))
                if merged:
                    unique[key][field] = list(merged)
        else:
            unique[key] = record
    ranked_result = rank_diagnostics(list(unique.values()))
    diagnostics = list(ranked_result.ranked)
    root = next((d for d in diagnostics if d["severity"] in {"blocker", "error"}), None)
    actions = []
    for record in diagnostics:
        for action in record.get("actions", []):
            if action not in actions:
                actions.append(action)
    result.update(
        schema_version=2,
        diagnostics=diagnostics,
        root_cause=root,
        recovery_start_step=root.get("recovery_start_step") if root else None,
        actions=actions,
        notices=[d for d in diagnostics if d["severity"] == "info"],
    )
    if not result["next_actions"]:
        result["next_actions"] = list(dict.fromkeys(a["label_fallback"] for a in actions))
