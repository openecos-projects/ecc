"""Output for the decisions a step's tool made on its own (the ledger's ``notices``).

``ecc run`` reports the notices of the steps it ran as warning records,
``kind=warning warning=<code> step=<step> reason=<message>``; ``ecc status``
gives each step's notice codes as ``notices``, and ``--json`` adds
``notice_details`` with the messages. The codes are those of
``chipcompiler.data.step.notices``.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from chipcompiler.cli.core.records import warning_record


def step_notices(step_record: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    notices = step_record.get("notices") if step_record is not None else None
    return [notice for notice in notices or [] if isinstance(notice, Mapping)]


def run_notice_records(engine_flow: Any, steps: Iterable[str | None]) -> list[dict[str, Any]]:
    """Warning records for the notices of the *steps* the run of *engine_flow* ran."""
    names = {name for name in steps if name}
    if not names:
        return []
    return [
        warning_record(
            str(notice.get("code")), step=record.get("name"), reason=notice.get("message")
        )
        for record in engine_flow.workspace.flow.data.get("steps", [])
        if isinstance(record, Mapping) and record.get("name") in names
        for notice in step_notices(record)
    ]


def status_notice_fields(step_record: Mapping[str, Any], *, json_output: bool) -> dict[str, Any]:
    notices = step_notices(step_record)
    if not notices:
        return {}
    fields: dict[str, Any] = {"notices": [notice.get("code") for notice in notices]}
    if json_output:
        fields["notice_details"] = [dict(notice) for notice in notices]
    return fields
