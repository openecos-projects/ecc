"""Output fields that say why a step or a run failed.

They project the failure record a failed step keeps in the ledger
(``chipcompiler.data.step.failure``). Every output mode gets the flat fields:

* ``failure_kind``: ``tool_error``, ``tool_crash``, ``outputs_missing``,
  ``cancelled``, ``interrupted``, ``engine_error``, ``input_error``,
  ``missing_tool`` or ``gate_blocked``;
* ``reason``: one line saying why;
* ``reason_log``: where the reason is in the step log, ``<log>:<line>``,
  relative to the workspace; ``<log>`` when no log line is the reason;
* ``failure_code`` and ``hint``: when ECC recognizes the cause, its stable
  code and what to do about it.

``--json`` output adds ``failure``, the whole record with its evidence lines.
"""

import os
from collections.abc import Mapping
from typing import Any

from chipcompiler.cli.core.output import disclosure_cmd

#: Failure kinds after which the step runs again unchanged with ``--resume``;
#: the values of ``chipcompiler.data.step.failure.FailureKind``.
RESUMABLE_FAILURES = frozenset({"cancelled", "interrupted"})
#: The kind of a failure that ``ecc doctor`` explains.
MISSING_TOOL = "missing_tool"


def failure_fields(step_record: Mapping[str, Any] | None, *, json_output: bool) -> dict[str, Any]:
    failure = step_record.get("failure") if step_record is not None else None
    if not isinstance(failure, Mapping):
        return {}
    fields: dict[str, Any] = {"failure_kind": failure.get("kind"), "reason": failure.get("summary")}
    location = _reason_location(failure)
    if location:
        fields["reason_log"] = location
    if failure.get("code"):
        fields.update(failure_code=failure["code"], hint=failure.get("hint"))
    if json_output:
        for key in ("confidence", "cause_step", "recovery_start_step"):
            if failure.get(key):
                fields[key] = failure[key]
        fields["failure"] = dict(failure)
    return fields


def run_failure_fields(
    flow_data: Any,
    failed_step: str | None,
    *,
    project: str | None,
    workspace: str | None,
    json_output: bool,
) -> dict[str, Any]:
    """The failed step of a run, why it failed, and the commands to read its log and resume.

    Resume after fixing the cause; only a cancelled or interrupted step runs
    again as it was.
    """
    if not failed_step:
        return {}
    steps = flow_data.get("steps", []) if isinstance(flow_data, Mapping) else []
    record = next(
        (step for step in steps if isinstance(step, Mapping) and step.get("name") == failed_step),
        None,
    )
    return {
        "failed_step": failed_step,
        **failure_fields(record, json_output=json_output),
        "log_cmd": disclosure_cmd(f"ecc log {failed_step}", project, workspace),
        "resume_cmd": disclosure_cmd("ecc run", project, workspace) + " --resume",
    }


def run_event_fields(workspace_dir: str, outcome: Any) -> dict[str, Any]:
    """The run id and, when the run wrote one, its event log relative to the workspace.

    *outcome* is the ``RunOutcome`` of a registered run, or None.
    """
    run_id = getattr(outcome, "run_id", None)
    if not run_id:
        return {}
    from chipcompiler.engine.events import events_path

    path = events_path(workspace_dir, run_id)
    if not path.is_file():
        return {"run_id": run_id}
    return {"run_id": run_id, "events": os.path.relpath(path, workspace_dir)}


def _reason_location(failure: Mapping[str, Any]) -> str | None:
    log = failure.get("log")
    if not log:
        return None
    evidence = failure.get("evidence")
    summary = str(failure.get("summary") or "")
    lines = [
        entry.get("line")
        for entry in (evidence if isinstance(evidence, list) else [])
        if isinstance(entry, Mapping)
        and entry.get("level") in ("error", "crash")
        and summary.endswith(str(entry.get("text")))
    ]
    return f"{log}:{lines[0]}" if lines else log
