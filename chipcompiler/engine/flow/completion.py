"""Shared EngineFlow completion hooks."""

import logging
import os
import time
from copy import deepcopy
from pathlib import Path
from typing import Literal

from chipcompiler.data.flow.document import ChecklistStatus
from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.layout import YosysStep
from chipcompiler.storage.ledger.writer import reset_step_record, validate_transition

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


def persist_step_ongoing_start(flow, workspace_step, step_tag: str, observer):
    """Atomically transition a step to Ongoing under ``ledger_lock`` with full retry rollback.

    Captures ``previous_flow_data`` BEFORE resetting ``Incomplete``/``Invalid`` states so any
    persistence ``False`` or exception restores the original record verbatim (R12-04).
    Returns ``(start_time, timing_constraints, previous_step)``.
    """
    previous_flow_data = deepcopy(flow.workspace.flow.data)
    try:
        reset_unfinished_terminal_state(flow, workspace_step, step_tag)
        start_time = time.time()
        timing_constraints = flow.timing_constraint_facts()
        flow_step = flow.get_step(workspace_step.name, workspace_step.tool)
        execution_marker = getattr(observer, "execution", None)
        operation_marker = getattr(observer, "runtime_operation", None)
        durable_run_id = (
            execution_marker.get("run_id")
            if isinstance(execution_marker, dict)
            and isinstance(execution_marker.get("run_id"), str)
            else (getattr(flow.workspace, "_ecc_run_id", None) or os.environ.get("ECOS_RUN_ID"))
        )
        valid_durable_run_id = (
            durable_run_id
            if isinstance(durable_run_id, str)
            and 0 < len(durable_run_id) <= 256
            and durable_run_id == durable_run_id.strip()
            else None
        )
        if isinstance(execution_marker, dict) or isinstance(operation_marker, dict):
            if flow_step is None:
                raise RuntimeError(f"cannot persist runtime operation marker for {step_tag}")
            validate_transition(
                flow_step.get("state"),
                StateEnum.Ongoing.value,
                workspace_step.name,
                workspace_step.tool,
            )
            info = flow_step.setdefault("info", {})
            flow_step.pop("resource_observation", None)
            if isinstance(execution_marker, dict):
                info["execution"] = {**execution_marker, "started_at": start_time}
            elif isinstance(operation_marker, dict):
                info["runtime_operation"] = {**operation_marker, "started_at": start_time}
            if valid_durable_run_id is not None:
                flow.workspace.flow.data["run_id"] = valid_durable_run_id
            flow_step["state"] = StateEnum.Ongoing.value
            if not flow.save():
                raise RuntimeError(f"failed to persist runtime operation marker for {step_tag}")
            flow_step = flow.get_step(workspace_step.name, workspace_step.tool)
        else:
            if valid_durable_run_id is not None:
                flow.workspace.flow.data["run_id"] = valid_durable_run_id
            if flow_step is not None:
                if not flow.set_state(
                    name=workspace_step.name,
                    tool=workspace_step.tool,
                    state=StateEnum.Ongoing,
                ):
                    raise RuntimeError(f"failed to persist ongoing state for {step_tag}")
                flow_step = flow.get_step(workspace_step.name, workspace_step.tool)
        return (
            start_time,
            timing_constraints,
            deepcopy(flow_step) if flow_step is not None else None,
        )
    except Exception:
        flow.workspace.flow.data = previous_flow_data
        raise


def finalize_interrupted_subflow(workspace_step, runtime, peak_memory_mb) -> list[dict]:
    """Mark the step's running subflow stages Incomplete; return them for the observer."""
    try:
        from chipcompiler.runtime.worker.events import finalize_interrupted_subflow as finalize

        return finalize(workspace_step, runtime, peak_memory_mb)
    except (Exception, SystemExit):
        logger.exception("Failed to finalize subflow after %s", workspace_step.name)
        return []


def refresh_signoff_checklist(workspace, workspace_step) -> bool:
    """Replace step/home checklists after the step's terminal flow state is saved."""
    try:
        from chipcompiler.tools.ecc.signoff_checklist import (
            rebuild_home_checklist,
            refresh_step_checklist,
        )

        if isinstance(workspace_step, YosysStep):
            current = workspace.flow.get_step(workspace_step.name, workspace_step.tool)
            if current and current.get("state") == StateEnum.Success.value:
                rebuild_home_checklist(workspace)
                return True

        refresh_step_checklist(workspace, workspace_step)
        return True
    except (Exception, SystemExit):
        logger.exception(
            "Failed to refresh signoff checklist after %s/%s",
            workspace_step.name,
            workspace_step.tool,
        )
        return False


def collect_step_garbage(workspace_step, step_tag: str) -> None:
    """Reclaim retired unpinned generations as best-effort post-Success maintenance."""
    step_directory = getattr(workspace_step, "directory", None)
    if not step_directory:
        return
    try:
        from chipcompiler.storage.generation.store import GenerationStore

        GenerationStore(
            Path(step_directory),
            str(workspace_step.name or "step"),
        ).collect_garbage()
    except Exception as exc:
        logger.warning("Best-effort generation GC failed for %s: %s", step_tag, exc)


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

        if isinstance(workspace_step, YosysStep):
            from chipcompiler.tools.yosys.metrics import add_synthesis_run_facts

            return add_synthesis_run_facts(flow.workspace, workspace_step)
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
