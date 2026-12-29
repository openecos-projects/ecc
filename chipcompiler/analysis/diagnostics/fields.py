"""Project failure summaries from persisted evidence."""

from collections.abc import Mapping
from typing import Any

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
