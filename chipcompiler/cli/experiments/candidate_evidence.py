from chipcompiler.cli.inspection.evidence_summary import (
    checklist_items,
    checklist_status,
    flow_status,
    item_blocked,
    qor_score,
    step_checklist_projection,
    step_status,
)


def step_checklist(step: dict, checklist: dict) -> str:
    projection = step_checklist_projection(step)
    if projection is not None:
        if projection.get("blocked") is True:
            return "blocked"
        return checklist_status(projection)
    items = step.get("checklist")
    if not isinstance(items, (list, dict)):
        items = [
            item for item in checklist_items(checklist) if item.get("step") == step.get("name")
        ]
    status = checklist_status(items if isinstance(items, dict) else {"checklist": items})
    if step_status(step) == "unstart" and status != "blocked":
        return "unknown"
    return status


def status_step_records(payload: object) -> list[dict]:
    """Return the step records from an `ecc status --json` payload."""
    if not isinstance(payload, list):
        return []
    return [
        record
        for record in payload
        if isinstance(record, dict) and isinstance(record.get("step"), str)
    ]


def normalized_step_statuses(flow: dict, status_payload: object) -> list[dict]:
    """Project flow.json steps or status step records into one status shape."""
    raw_steps = flow.get("steps") if isinstance(flow, dict) else None
    records = (
        [step for step in raw_steps if isinstance(step, dict)]
        if isinstance(raw_steps, list)
        else []
    )
    if not records:
        records = [
            {
                "name": record["step"],
                "status": record.get("status", "unknown"),
                "checklist_status": {
                    "status": record.get("checklist_status", "unknown"),
                    "blocked": record.get("checklist_blocked") is True,
                },
            }
            for record in status_step_records(status_payload)
        ]
    return [
        {
            "name": step.get("name", "unknown"),
            "status": step_status(step),
            "checklist": step_checklist(step, {}),
        }
        for step in records
    ]


def _signoff_status(payload: dict | list | str | int | float | None) -> str:
    if isinstance(payload, dict):
        return str(payload.get("status", "unknown"))
    if isinstance(payload, list):
        for record in payload:
            if isinstance(record, dict) and record.get("signoff") == "check":
                return str(record.get("status", "unknown"))
    return "unknown"


def _violation_count(payload: dict | list | str | int | float | None) -> int | str:
    if not isinstance(payload, list):
        return "unknown"
    required = {"drc_clean", "lvs_clean", "sta_setup_clean", "sta_hold_clean"}
    counts = {}
    for record in payload:
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("gate"), str)
            or record["gate"] not in required
        ):
            continue
        count = record.get("violation_count")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            counts[record["gate"]] = count
    return sum(counts.values()) if set(counts) == required else "unknown"


def candidate_evidence(
    flow: dict,
    checklist: dict,
    qor: dict,
    *,
    exit_code: int,
    status_code: int,
    signoff_code: int,
    signoff_payload: dict | list | str | int | float | None,
) -> dict:
    raw_steps = flow.get("steps")
    steps = raw_steps if isinstance(raw_steps, list) else []
    step_statuses = [
        {
            "name": step.get("name", "unknown"),
            "status": step_status(step),
            "checklist": step_checklist(step, checklist),
        }
        for step in steps
        if isinstance(step, dict)
    ]
    state = flow_status(flow)
    score = qor_score(qor)
    checks = checklist_status(checklist)
    blocked = (
        state == "blocked"
        or checks == "blocked"
        or any(item_blocked(item) for item in checklist_items(checklist))
        or any(step["checklist"] == "blocked" for step in step_statuses)
    )
    if exit_code != 0 or status_code != 0 or state == "failed":
        status = "failed"
    elif blocked:
        status = "blocked"
    elif signoff_code not in {0, 7}:
        status = "failed"
    elif (
        signoff_code == 7
        or _signoff_status(signoff_payload) != "pass"
        or state not in {"success", "passed"}
        or checks != "passed"
        or score is None
        or not step_statuses
        or any(step["status"] not in {"success", "passed"} for step in step_statuses)
    ):
        status = "unknown"
    else:
        status = "passed"
    return {
        "status": status,
        "step_statuses": step_statuses,
        "qor_score": score,
        "violation_count": _violation_count(signoff_payload),
        "signoff_exit_code": signoff_code,
        "workspace_status_exit_code": status_code,
    }
