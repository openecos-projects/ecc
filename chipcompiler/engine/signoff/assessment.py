from typing import Any, TypedDict

from chipcompiler.data import ADVISORY_FLOW_STEPS, StepEnum
from chipcompiler.data.checklist import workspace_checklist_path
from chipcompiler.data.step import STEP_DIRECTORIES, unindexed_step_directory
from chipcompiler.engine.signoff.lineage import SignoffLineageContext, resolve_signoff_lineage
from chipcompiler.engine.snapshot.limits import (
    CHECKLIST_READ_MAX_BYTES,
    read_bounded_json_object,
)
from chipcompiler.utility import JsonObject

_REVIEW_GROUPS: tuple[tuple[str, str], ...] = (
    ("initial", "Initial"),
    ("config", "Config"),
    ("harden", "Harden"),
    ("final_design", "Final Design"),
    ("sta", "STA"),
    ("spef", "SPEF"),
    ("reports", "Reports"),
)


class _ReviewGroup(TypedDict):
    id: str
    label: str
    available: int
    expected: int
    blocked: list[dict]
    attention: list[dict]


def _step_blocks_assessment(step: object) -> bool:
    if not isinstance(step, dict):
        return True
    record = JsonObject(step)
    name = record.get("name")
    state = str(record.get("state", ""))
    if state in {"Success", "Skipped"}:
        return False
    return not (isinstance(name, str) and name in ADVISORY_FLOW_STEPS and state == "Incomplete")


def assessment_steps(workspace: Any) -> list[dict] | None:
    """None means the flow blocks assessment; an empty list has no live steps."""
    flow = getattr(workspace, "flow", None)
    steps_fn = getattr(flow, "steps", None)
    if callable(steps_fn):
        try:
            raw_steps = steps_fn()
        except (FileNotFoundError, ValueError):
            return None
    else:
        flow_data = getattr(flow, "data", None)
        raw_steps = flow_data.get("steps", []) if isinstance(flow_data, dict) else []
    if not isinstance(raw_steps, list):
        return []
    return None if any(map(_step_blocks_assessment, raw_steps)) else raw_steps


def build_signoff_assessment(
    workspace: Any,
    *,
    checklist: dict[str, Any] | None = None,
    resolve_lineage: bool = True,
    workspace_id: str | None = None,
    lineage: SignoffLineageContext | None = None,
) -> dict[str, Any]:
    if lineage is None and getattr(workspace, "directory", None):
        lineage = resolve_signoff_lineage(
            workspace, resolve_lineage=resolve_lineage, workspace_id=workspace_id
        )
    provenance = lineage.to_summary_dict() if lineage is not None else None
    if assessment_steps(workspace) is None:
        return _unavailable_assessment(provenance=provenance)
    if checklist is None:
        if not getattr(workspace, "directory", None):
            return _unavailable_assessment(provenance=provenance)
        checklist_result = read_bounded_json_object(
            workspace_checklist_path(workspace.directory),
            CHECKLIST_READ_MAX_BYTES,
        )
        checklist = checklist_result.data if checklist_result.status == "available" else {}
    if (
        not isinstance(checklist, dict)
        or checklist.get("schema_version") != 3
        or checklist.get("kind") != "signoff_checklist"
        or not isinstance(checklist.get("checklist"), list)
    ):
        return _unavailable_assessment(provenance=provenance)

    groups: dict[str, _ReviewGroup] = {}
    for group_id, label in _REVIEW_GROUPS:
        groups[group_id] = {
            "id": group_id,
            "label": label,
            "available": 0,
            "expected": 0,
            "blocked": [],
            "attention": [],
        }
    for item in checklist.get("checklist", []):
        if not isinstance(item, dict):
            continue
        group = groups[_group_for(item)]
        group["expected"] += 1
        if item.get("state") == "pass":
            group["available"] += 1
        elif item.get("blocked") is True:
            group["blocked"].append(_detail(item))
        else:
            group["attention"].append(_detail(item))

    review_groups = []
    risks = []
    for group_id, _label in _REVIEW_GROUPS:
        group = groups[group_id]
        blocked = group["blocked"]
        attention = group["attention"]
        if blocked:
            status = "blocked"
            summary = f"{len(blocked)} blocking checklist requirements"
            risks.append(_risk(group, "blocked", blocked, summary))
            if attention:
                risks.append(
                    _risk(
                        group,
                        "warning",
                        attention,
                        f"{len(attention)} attention-only checklist requirements",
                    )
                )
        elif attention:
            status = "attention"
            summary = f"{len(attention)} attention-only checklist requirements"
            risks.append(_risk(group, "warning", attention, summary))
        else:
            status = "ready"
            summary = (
                f"{group['available']} of {group['expected']} requirements ready"
                if group["expected"]
                else "No requirements"
            )
        review_groups.append(
            {
                "id": group_id,
                "label": group["label"],
                "status": status,
                "available": group["available"],
                "expected": group["expected"],
                "summary": summary,
            }
        )

    status = checklist.get("status")
    result: dict[str, Any] = {
        "status": status if status in {"ready", "attention", "blocked"} else "blocked",
        "groups": review_groups,
        "risks": sorted(risks, key=lambda risk: risk["severity"] != "blocked"),
    }
    if provenance is not None:
        result["provenance"] = provenance
    return result


def _risk(group: _ReviewGroup, severity: str, details: list[dict], summary: str) -> dict:
    result = "requirements block export" if severity == "blocked" else "attention"
    return {
        "severity": severity,
        "title": f"{group['label']} signoff {result}",
        "summary": summary,
        "details": details,
    }


def _detail(item: dict) -> dict:
    source = item.get("source", {})
    source = source if isinstance(source, dict) else {}
    evidence = item.get("evidence", [])
    return {
        "kind": item.get("category", "checklist"),
        "label": item.get("title", "Checklist item"),
        "location": source.get("path", "home/checklist.json"),
        "reason": item.get("summary", ""),
        "owner": item.get("owner", "checklist"),
        "policy": item.get("policy", "warn"),
        "state": item.get("state", "unavailable"),
        "evidence": evidence if isinstance(evidence, list) else [],
    }


def _group_for(item: dict) -> str:
    step = str(item.get("step", ""))
    category = str(item.get("category", ""))
    source = item.get("source", {})
    path = source.get("path", "") if isinstance(source, dict) else ""
    # Step directories group by their unindexed name (19_sta_ecc -> sta_ecc).
    head, separator, rest = str(path).partition("/")
    path = f"{unindexed_step_directory(head)}{separator}{rest}"
    if category == "configuration" or path.startswith("config/"):
        return "config"
    if category == "provenance" or path.startswith(("origin/", "initial/")):
        return "initial"
    if step == StepEnum.HARDEN.value or path.startswith(
        (f"{STEP_DIRECTORIES[StepEnum.HARDEN.value]}/", "harden/")
    ):
        return "harden"
    if step == "sta" or path.startswith(
        (f"{STEP_DIRECTORIES[StepEnum.STA.value]}/", "final/timing/sta/")
    ):
        return "sta"
    if step == StepEnum.RCX.value or path.startswith(
        (f"{STEP_DIRECTORIES[StepEnum.RCX.value]}/", "final/timing/spef/")
    ):
        return "spef"
    if step in {StepEnum.ROUTING.value, "drc", "lvs", "filler"} or path.startswith(
        (
            f"{STEP_DIRECTORIES[StepEnum.ROUTING.value]}/",
            f"{STEP_DIRECTORIES[StepEnum.DRC.value]}/",
            f"{STEP_DIRECTORIES[StepEnum.LVS.value]}/",
            f"{STEP_DIRECTORIES[StepEnum.FILLER.value]}/",
            "final/design/",
        )
    ):
        return "final_design"
    return "reports"


def _unavailable_assessment(*, provenance: dict[str, Any] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "blocked",
        "groups": [
            {
                "id": group_id,
                "label": label,
                "status": "blocked" if group_id == "reports" else "ready",
                "available": 0,
                "expected": 0,
                "summary": (
                    "Checklist unavailable" if group_id == "reports" else "No requirements"
                ),
            }
            for group_id, label in _REVIEW_GROUPS
        ],
        "risks": [
            {
                "severity": "blocked",
                "title": "Signoff checklist unavailable",
                "summary": "Re-run signoff inspection after current-output analysis completes.",
                "details": [],
            }
        ],
    }
    if provenance is not None:
        result["provenance"] = provenance
    return result
