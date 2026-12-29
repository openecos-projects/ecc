from pathlib import Path

from chipcompiler.analysis.diagnostics import qor as qor_evidence
from chipcompiler.analysis.diagnostics.evidence import step_checklist_projection
from chipcompiler.cli.core.output import flow_step_status
from chipcompiler.cli.inspection.project_checkers import checker_evidence
from chipcompiler.cli.inspection.runtime import runtime_summary
from chipcompiler.data.flow.document import _validate_step_states
from chipcompiler.data.flow.policy import ledger_category
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import FlowStepCategory, flow_step_policy
from chipcompiler.project.ledger import read_workspace_flow_ledger
from chipcompiler.project.records.manifest import ProjectManifest
from chipcompiler.project.workspace_state import project_workspace_state


def build_project_matrix(manifest: ProjectManifest) -> dict:
    columns = {}
    rows = []
    warnings = []
    for workspace in manifest.workspaces:
        root = Path(workspace.workspace_path)
        ledger = read_workspace_flow_ledger(
            root,
            max_bytes=qor_evidence.ENGINEERING_SNAPSHOT_MAX_BYTES,
            validate_records=False,
            reject_duplicate_identities=True,
        )
        steps = list(ledger.steps)
        flow_status = ledger.raw_flow_status or ledger.availability
        ws_state = project_workspace_state(manifest, workspace, ledger=ledger)
        # Unknown policies are errors even if a different step has a bad category.
        for step in steps:
            flow_step_policy(step["name"])
        try:
            if ledger.document is not None:
                _validate_step_states(ledger.document)
            categories = [ledger_category(step).value for step in steps]
        except ValueError:
            steps, categories, flow_status = [], [], "invalid"
        qor = qor_evidence.read_workspace_qor(root, flow=(steps, flow_status))
        if ws_state.run_state in {"running", "running_remote"}:
            qor["provisional"] = True
        if ws_state.runtime.needs_attention:
            detail = ws_state.runtime.issue or ws_state.runtime.orphan_reason
            warnings.append(f"{workspace.workspace_id}: {ws_state.run_state}: {detail}")
        if flow_status in {"missing", "invalid", "oversized"}:
            warnings.append(f"{workspace.workspace_id}: flow {flow_status}")
        if qor["availability"] != "available":
            warnings.append(f"{workspace.workspace_id}: QoR {qor['availability']}")
        try:
            directories = StepDirectories.from_records(root, steps)
        except ValueError:
            # A relaxed ledger may lack directories. Validate its checkers
            # individually instead of inferring paths from unrelated artifacts.
            directories = StepDirectories.empty(root)
        cells = []
        for step, category in zip(steps, categories, strict=True):
            identity = (step["name"], step["tool"])
            columns.setdefault(
                identity,
                {
                    "step": step["name"],
                    "token": step["name"],
                    "tool": step["tool"],
                },
            )
            state = flow_step_status(step["state"])
            checker = (
                checker_evidence(root, step, manifest.design_name, directories=directories)
                if category == FlowStepCategory.CHECKER.value
                else None
            )
            if checker is not None and checker["availability"] not in {
                "available",
                "not_applicable",
            }:
                warnings.append(
                    f"{workspace.workspace_id}: {step['name']} checker {checker['availability']}"
                )
            projection = step_checklist_projection(step) or {}
            cells.append(
                {
                    "step": step["name"],
                    "tool": step["tool"],
                    "state": state,
                    "category": category,
                    "checker": checker,
                    "checklist_status": projection.get("status"),
                    "checklist_blocked": bool(projection.get("blocked")),
                    "checklist_failed_items": projection.get("failed_items", []),
                }
            )
        row = {
            "workspace_id": workspace.workspace_id,
            "workspace": str(root),
            "manifest_status": workspace.status,
            "status": ws_state.status,
            "archived": ws_state.archived,
            "flow_state": ws_state.flow_state,
            "run_state": ws_state.run_state,
            "flow_status": flow_status,
            "qor": qor,
            "steps": cells,
        }
        if ws_state.run_state != "idle":
            row["runtime"] = runtime_summary(ws_state, manifest.project_dir)
        rows.append(row)
    rows.sort(key=lambda row: (row["qor"]["score"] is None, -(row["qor"]["score"] or 0)))
    rank = 0
    for row in rows:
        if row["qor"]["score"] is not None:
            rank += 1
            row["rank"] = rank
        else:
            row["rank"] = None
    profiles = {
        (row["qor"]["scoring_engine"], row["qor"]["profile"])
        for row in rows
        if row["qor"]["score"] is not None
    }
    if len(profiles) > 1:
        warnings.append(
            "Scores use different profiles; numeric ordering is not a comparable design ranking."
        )
    return {
        "report": "project",
        "schema_version": 1,
        "project": manifest.project_dir,
        "design": manifest.design_name,
        "status": "partial" if warnings else "available",
        "sort": "qor_score_descending_missing_last_manifest_order_ties",
        "columns": list(columns.values()),
        "workspaces": rows,
        "warnings": warnings,
    }
