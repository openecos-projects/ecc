from pathlib import Path

from chipcompiler.cli.core.output import flow_step_status
from chipcompiler.cli.inspection.project_checkers import checker_evidence
from chipcompiler.cli.inspection.qor_evidence import read_workspace_flow, read_workspace_qor
from chipcompiler.data.flow.policy import ledger_category
from chipcompiler.data.types import FlowStepCategory
from chipcompiler.project.manifest import ProjectManifest


def build_project_matrix(manifest: ProjectManifest) -> dict:
    columns = {}
    rows = []
    warnings = []
    for workspace in manifest.workspaces:
        root = Path(workspace.workspace_path)
        steps, flow_status = read_workspace_flow(root)
        qor = read_workspace_qor(root, flow=(steps, flow_status))
        if flow_status in {"missing", "invalid", "oversized"}:
            warnings.append(f"{workspace.workspace_id}: flow {flow_status}")
        if qor["availability"] != "available":
            warnings.append(f"{workspace.workspace_id}: QoR {qor['availability']}")
        cells = []
        for step in steps:
            identity = (step["name"], step["tool"])
            columns.setdefault(
                identity,
                {
                    "step": step["name"],
                    "token": step["name"],
                    "tool": step["tool"],
                },
            )
            category = ledger_category(step).value
            state = flow_step_status(step["state"])
            checker = (
                checker_evidence(root, step, manifest.design_name)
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
            cells.append(
                {
                    "step": step["name"],
                    "tool": step["tool"],
                    "state": state,
                    "category": category,
                    "checker": checker,
                    "checklist_status": (
                        step.get("checklist_status", {}).get("status")
                        if isinstance(step.get("checklist_status"), dict)
                        else None
                    ),
                    "checklist_blocked": bool(step.get("checklist_status", {}).get("blocked"))
                    if isinstance(step.get("checklist_status"), dict)
                    else False,
                    "checklist_failed_items": (
                        step.get("checklist_status", {}).get("failed_items", [])
                        if isinstance(step.get("checklist_status"), dict)
                        else []
                    ),
                }
            )
        rows.append(
            {
                "workspace_id": workspace.workspace_id,
                "workspace": str(root),
                "manifest_status": workspace.status,
                "flow_status": flow_status,
                "qor": qor,
                "steps": cells,
            }
        )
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
