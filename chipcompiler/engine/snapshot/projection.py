"""Project fallback workspace metadata and bounded checklist fields into a snapshot."""

from typing import Any

from chipcompiler.engine.snapshot.limits import EngineeringSnapshotError
from chipcompiler.utility import JsonObject

_CHECKLIST_PROJECTION_MAX_ITEMS = 512


def minimal_workspace_projection(workspace: Any) -> dict[str, Any]:
    design = getattr(workspace, "design", None)
    flow = getattr(workspace, "flow", None)
    flow_data = getattr(flow, "data", {})
    steps = flow_data.get("steps", []) if isinstance(flow_data, dict) else []
    names = [str(step.get("name")) for step in steps if isinstance(step, dict) and step.get("name")]
    return {
        "workspaceSpec": {
            "schemaVersion": 1,
            "design": {
                "name": str(getattr(design, "name", "")),
                "topModule": str(getattr(design, "top_module", "")),
                "clockPort": "",
            },
            "inputMode": "rtl",
            "inputs": [],
            "pdk": {"familyId": "", "version": "", "mode": "default"},
            "flow": {
                "flowId": "custom",
                **({"fromStepId": names[0], "throughStepId": names[-1]} if names else {}),
            },
            "parameters": {},
        },
        "workspaceBindings": {"inputs": {}, "pdk": {"root": "", "version": ""}},
    }


def checklist_projection(checklist: dict[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(checklist, dict)
        or checklist.get("schema_version") != 3
        or checklist.get("kind") != "signoff_checklist"
    ):
        return {"items": []}
    items = checklist.get("checklist")
    if not isinstance(items, list):
        return {"items": []}
    if len(items) > _CHECKLIST_PROJECTION_MAX_ITEMS:
        raise EngineeringSnapshotError(
            f"Signoff checklist exceeds {_CHECKLIST_PROJECTION_MAX_ITEMS} items"
        )
    projection = {"items": [_checklist_item(item) for item in items if isinstance(item, dict)]}
    status = checklist.get("status")
    if status in {"ready", "attention", "blocked"}:
        projection["status"] = status
    requirements_status = checklist.get("requirements_status")
    if requirements_status in {"none", "present"}:
        projection["requirementsStatus"] = requirements_status
    return projection


def _checklist_item(item: dict[str, Any]) -> dict[str, Any]:
    fields = JsonObject(item)
    return {
        "id": fields.get_str("id"),
        "title": fields.get_str("title"),
        "state": fields.get_str("state"),
        "blocked": item.get("blocked") is True,
        "step": fields.get_str("step"),
        "category": fields.get_str("category"),
        "summary": fields.get_str("summary"),
    }
