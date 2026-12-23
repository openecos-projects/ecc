"""Transport-neutral recovery for interrupted Workspace flow steps."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from chipcompiler.data import StateEnum
from chipcompiler.data.flow.document import STEP_RESULTS_DIGEST_FIELD
from chipcompiler.data.step.failure import FailureKind, step_failure
from chipcompiler.data.step.results import (
    apply_step_results,
    persist_step_results,
    restore_step_results,
    results_digest,
)
from chipcompiler.utility import json_read, json_write


def recover_interrupted_run(
    workspace_dir: str | Path,
    *,
    run_id: str | None,
    allow_markerless: bool,
) -> tuple[str, ...]:
    """Mark eligible Ongoing steps incomplete and clear execution markers."""
    workspace = Path(workspace_dir)
    flow_path = workspace / "home" / "flow.json"
    source = json_read(flow_path)
    if not isinstance(source, dict):
        raise OSError(f"failed to read Workspace flow: {flow_path}")
    updated = deepcopy(source)
    raw_steps = updated.get("steps")
    digest = updated.get(STEP_RESULTS_DIGEST_FIELD)
    digest_matched = (
        isinstance(raw_steps, list)
        and isinstance(digest, str)
        and digest == results_digest(raw_steps)
    )
    if digest_matched:
        apply_step_results(updated, workspace, digest_field=STEP_RESULTS_DIGEST_FIELD)

    recovered: list[str] = []
    for step in updated.get("steps", []):
        if not isinstance(step, dict) or step.get("state") != StateEnum.Ongoing.value:
            continue
        raw_info = step.get("info")
        info = raw_info if isinstance(raw_info, dict) else {}
        execution = info.get("execution")
        runtime_operation = info.get("runtime_operation")
        eligible = False
        if isinstance(execution, dict):
            marker_run_id = execution.get("run_id")
            eligible = (
                execution.get("schema_version") == 1
                and isinstance(marker_run_id, str)
                and bool(marker_run_id)
                and (run_id is None or marker_run_id == run_id)
            )
        elif isinstance(runtime_operation, dict):
            marker_id = runtime_operation.get("operation_id")
            eligible = run_id is None or marker_id == run_id
        elif allow_markerless:
            eligible = True
        if not eligible:
            continue
        step["state"] = StateEnum.Imcomplete.value
        step["failure"] = step_failure(
            FailureKind.INTERRUPTED,
            "the ECC run executing this step stopped before the step finished",
            log_file=None,
            workspace_dir=workspace_dir,
        )
        info.pop("execution", None)
        info.pop("runtime_operation", None)
        recovered.append(str(step.get("name", "")))
    if not recovered:
        return ()

    written = []
    if digest_matched and isinstance(raw_steps, list):
        records = [step for step in raw_steps if isinstance(step, dict)]
        written = persist_step_results(workspace, records)
        updated[STEP_RESULTS_DIGEST_FIELD] = results_digest(records)
    if not json_write(flow_path, updated):
        restore_step_results(written)
        raise OSError(f"failed to save recovered flow state: {flow_path}")
    return tuple(recovered)
