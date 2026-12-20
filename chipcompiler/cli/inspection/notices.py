"""Output for the decisions a step's tool made on its own (the ledger's ``notices``).

``ecc run`` reports the notices of the steps it ran as warning records,
``kind=warning warning=<code> steps=<steps> reason=<message>``: one record for
the steps whose notices say the same. ``ecc status`` gives each step's notice
codes as ``notices``, and ``--json`` adds ``notice_details`` with the whole
notices. Both leave out a notice about a setting at its default (level
``info``), which asks for nothing; ``notice_details`` and the run event log
keep it. The codes are those of ``chipcompiler.data.step.notices``.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from chipcompiler.analysis.diagnostics.notices import run_notices
from chipcompiler.cli.core.records import warning_record
from chipcompiler.data.step.notice_types import INFO


def step_notices(step_record: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    notices = step_record.get("notices") if step_record is not None else None
    return [notice for notice in notices or [] if isinstance(notice, Mapping)]


def run_notice_records(engine_flow: Any, steps: Iterable[str | None]) -> list[dict[str, Any]]:
    """Warning records for the notices of the *steps* the run of *engine_flow* ran."""
    names = {name for name in steps if name}
    if not names:
        return []
    notices = run_notices(
        (str(record.get("name")), notice)
        for record in engine_flow.workspace.flow.data.get("steps", [])
        if isinstance(record, Mapping) and record.get("name") in names
        for notice in step_notices(record)
    )
    return [
        warning_record(notice["code"], steps=notice["steps"], reason=notice["message"])
        for notice in notices
    ]


def status_notice_fields(step_record: Mapping[str, Any], *, json_output: bool) -> dict[str, Any]:
    notices = step_notices(step_record)
    fields: dict[str, Any] = {}
    codes = [notice.get("code") for notice in notices if notice.get("level") != INFO]
    if codes:
        fields["notices"] = codes
    if json_output and notices:
        fields["notice_details"] = [dict(notice) for notice in notices]
    return fields
