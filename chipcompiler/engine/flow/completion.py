"""Shared EngineFlow completion hooks."""

import logging
from pathlib import Path
from typing import Literal

from chipcompiler.data import StateEnum
from chipcompiler.data.flow.document import ChecklistStatus
from chipcompiler.data.flow.ledger import reset_step_record

logger = logging.getLogger(__name__)


def summarize_step_checklist(workspace_step, *, succeeded: bool) -> ChecklistStatus | None:
    """Return a compact checklist gate projection for flow.json.

    Only a step that *succeeded* can pass its checklist: the ready checklist of
    a step that failed or was cancelled is ``unknown``. A blocked item still
    makes it ``blocked``.
    """
    path = getattr(getattr(workspace_step, "checklist", None), "path", None)
    if not path:
        return None
    try:
        from chipcompiler.utility import json_read

        data = json_read(Path(path))
    except (OSError, TypeError, ValueError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("checklist"), list):
        return {
            "status": "unknown",
            "blocked": False,
            "failed_items": [],
            "source": _checklist_source(path),
        }
    raw_status = data.get("status")
    status_value: Literal["passed", "blocked", "attention", "unknown"]
    if raw_status == "ready":
        status_value = "passed" if succeeded else "unknown"
    elif raw_status == "blocked":
        status_value = "blocked"
    elif raw_status == "attention":
        status_value = "attention"
    else:
        status_value = "unknown"
    failed_items = [
        item.get("id") or item.get("title", "")
        for item in data["checklist"]
        if isinstance(item, dict) and item.get("blocked") is True
    ]
    result: ChecklistStatus = {
        "status": status_value,
        "blocked": status_value == "blocked",
        "failed_items": failed_items,
        "source": _checklist_source(path),
    }
    if isinstance(data.get("summary"), dict):
        result["summary"] = dict(data["summary"])
    if data.get("requirements_status") in {"none", "present"}:
        result["requirements_status"] = data["requirements_status"]
    if isinstance(data.get("checker_revision"), str):
        result["revision"] = data["checker_revision"]
    if isinstance(data.get("generated_at"), str):
        result["updated_at"] = data["generated_at"]
    return result


def _checklist_source(path: Path) -> str:
    workspace_root = path.parent.parent
    if (workspace_root / "home").is_dir():
        try:
            return path.relative_to(workspace_root).as_posix()
        except ValueError:
            pass
    return str(path)


def sync_step_checklist(flow, workspace_step) -> ChecklistStatus | None:
    """Persist checklist projection before publishing step completion."""
    current = flow.get_step(workspace_step.name, workspace_step.tool)
    succeeded = current is not None and current.get("state") == StateEnum.Success.value
    projection = summarize_step_checklist(workspace_step, succeeded=succeeded)
    if projection is None:
        return None
    if current is None:
        return projection
    current.pop("checklist", None)
    current.pop("checklist_waiver", None)
    current["checklist_status"] = projection
    if not flow.save():
        raise RuntimeError(
            "failed to persist checklist projection for "
            f"{workspace_step.name}/{workspace_step.tool}"
        )
    return projection


def reset_unfinished_terminal_state(flow, workspace_step, step_tag) -> None:
    """Reset current unfinished terminal states before a rerun."""
    old_step = flow.get_step(name=workspace_step.name, tool=workspace_step.tool)
    if old_step is None:
        return
    persisted = old_step.get("state")
    if persisted in {"Incomplete", "Invalid"}:
        logger.warning(
            "Resetting %s state '%s' -> Unstart",
            step_tag,
            persisted,
        )
        reset_step_record(old_step)


def finalize_interrupted_subflow(workspace_step, runtime, peak_memory_mb) -> list[dict]:
    """Mark the step's running subflow stages Incomplete; return them for the observer."""
    try:
        from chipcompiler.engine.subflow_events import finalize_interrupted_subflow as finalize

        return finalize(workspace_step, runtime, peak_memory_mb)
    except (Exception, SystemExit):
        logger.exception("Failed to finalize subflow after %s", workspace_step.name)
        return []


def refresh_signoff_checklist(workspace, workspace_step) -> bool:
    """Replace step/home checklists after the step's terminal flow state is saved."""
    try:
        from chipcompiler.tools.ecc.signoff_checklist import refresh_step_checklist

        refresh_step_checklist(workspace, workspace_step)
        return True
    except (Exception, SystemExit):
        logger.exception(
            "Failed to refresh signoff checklist after %s/%s",
            workspace_step.name,
            workspace_step.tool,
        )
        return False


def refresh_qor_report(workspace, step_tag: str) -> bool:
    """Refresh the inspection report without changing flow completion policy."""
    try:
        from chipcompiler.analysis.qor import refresh_workspace_qor_report

        refresh_workspace_qor_report(workspace)
        return True
    except Exception:
        workspace.logger.exception("[QOR] %s failed to refresh the workspace QoR report", step_tag)
        return False


def save_step_qor_facts(
    flow,
    workspace_step,
    step_tag: str,
    *,
    elapsed: float,
    peak_memory_mb: float,
    timing_constraints: dict,
    placement_only: bool,
) -> bool:
    """Save a succeeded step's run facts and refresh its analysis; failures only warn.

    Runs after the ledger commits the step's Success, so a failure here never
    rolls the state back.
    """
    try:
        if not flow.save_step_flow_facts(
            workspace_step=workspace_step,
            state=StateEnum.Success,
            runtime_seconds=elapsed,
            peak_memory_mb=peak_memory_mb,
            timing_constraints=timing_constraints,
        ):
            # LEC steps have no step features; nothing is lost.
            flow.workspace.logger.debug(
                "[QOR] %s has no step feature path; run facts were not saved",
                step_tag,
            )
            return False
    except Exception:
        flow.workspace.logger.exception(
            "[QOR] %s failed to save run facts after the step succeeded",
            step_tag,
        )
        return False
    try:
        from chipcompiler.tools import build_step_metrics

        if not placement_only and (
            build_step_metrics(workspace=flow.workspace, step=workspace_step) is None
        ):
            # The step's tool has no metrics for it (pre_floorplan, ...).
            flow.workspace.logger.debug(
                "[QOR] %s run facts saved; analysis refresh unavailable",
                step_tag,
            )
    except Exception:
        flow.workspace.logger.exception(
            "[QOR] %s failed to refresh analysis after saving run facts",
            step_tag,
        )
        return False
    return True
