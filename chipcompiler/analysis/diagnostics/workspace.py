"""Summarize a workspace's recorded failures, checklist and QoR evidence."""

import json
from pathlib import Path
from typing import Any

from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.flow.document import STEP_RESULTS_DIGEST_FIELD
from chipcompiler.data.step.projection import apply_step_results
from chipcompiler.data.types import ADVISORY_FLOW_STEPS

from .evidence import checklist_items, checklist_status, flow_status, item_blocked, step_status
from .fields import MISSING_TOOL, RESUMABLE_FAILURES, failure_fields
from .qor import read_workspace_qor


def diagnose_workspace(
    project: Path, workspace_name: str, workspace_dir: Path | None = None
) -> dict[str, Any]:
    workspace = workspace_dir or workspace_path(project, workspace_name)
    flow_value = load_json(workspace / "home" / "flow.json", {})
    checklist_value = load_json(workspace / "home" / CHECKLIST_FILENAME, {})
    flow = flow_value if isinstance(flow_value, dict) else {}
    apply_step_results(flow, workspace, digest_field=STEP_RESULTS_DIGEST_FIELD)
    checklist = checklist_value if isinstance(checklist_value, dict) else {}
    steps = flow.get("steps", [])
    failed_steps = []
    failures = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        state = step_status(step)
        if state not in {"failed", "blocked", "error", "incomplete", "invalid"}:
            continue
        if state == "incomplete" and step.get("name") in ADVISORY_FLOW_STEPS:
            continue
        name = step.get("name", step.get("id", "unknown"))
        failed_steps.append(name)
        if fields := failure_fields(step, json_output=False):
            failures.append({"step": name, **fields})
    flow_state = flow_status(flow)
    items = checklist_items(checklist)
    blocked_items = [item.get("id", "unknown") for item in items if item_blocked(item)]
    checks_state = checklist_status(checklist)
    score = read_workspace_qor(workspace, allow_legacy=True)["score"]
    missing = [
        str(path.relative_to(workspace))
        for path in (workspace / "home" / "flow.json", workspace / "home" / CHECKLIST_FILENAME)
        if not path.is_file()
    ]
    status = (
        "failed"
        if failed_steps or flow_state == "failed"
        else "blocked"
        if blocked_items or checks_state == "blocked"
        else "attention"
        if missing or score is None or flow_state != "success" or checks_state != "passed"
        else "passed"
    )
    selector = f"--project {project} --workspace {workspace_name}"
    actions = []
    # A cancelled or interrupted step runs again as it was. Any other failure
    # has a cause to fix first, which no command does, so resuming is not
    # offered: run in order, the actions would only repeat the failure.
    kinds = {failure["step"]: failure["failure_kind"] for failure in failures}
    resumable = bool(failed_steps) and kinds.get(failed_steps[0]) in RESUMABLE_FAILURES
    if failed_steps and kinds.get(failed_steps[0]) == MISSING_TOOL:
        actions.append(f"ecc doctor --project {project}")
    elif failed_steps and not resumable:
        actions.append(f"ecc log {failed_steps[0]} {selector}")
    if blocked_items:
        actions.append(f"ecc report checklist {selector}")
    if resumable or (blocked_items and not failed_steps):
        actions.append(f"ecc run {selector} --resume")
    return {
        "status": status,
        "project": str(project),
        "workspace": str(workspace),
        "flow": {
            "status": flow_state,
            "failed_steps": failed_steps,
            "failures": failures,
        },
        "checklist": {
            "status": checks_state,
            "blocked_count": len(blocked_items),
            "blocked_items": blocked_items,
        },
        "qor": {
            "available": score is not None,
            "score": score if score is not None else "unknown",
        },
        "missing_artifacts": missing,
        "next_actions": actions,
    }


def workspace_path(project: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (project / value).resolve()


def load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default
