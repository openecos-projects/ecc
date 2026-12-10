"""Recognized decisions a tool made on its own while a step ran.

A step can succeed and still not do what was asked: DreamPlace ignores a
``place.target_density`` below the design's utilization and places at the
utilization instead. Such decisions appear only as a warning among many in the
step log; recognizing them gives each a stable code and one line that says
what happened and what to change. A finished step keeps them in its ledger
record (``notices``); ``ecc run``, ``ecc status`` and the run event log
(``step.notice``) report them from there. The codes:

* ``place.target_density_ignored``: DreamPlace replaced a target density
  below the design utilization with the utilization.

A notice has a ``level``. ``warning``: somebody chose the setting (project,
workspace or run) and it did not take effect, so there is something to change.
``info``: the setting was at its default, so nobody has to do anything; the
ledger and the event log keep it, ``ecc run`` and ``ecc status`` do not show it.

:func:`run_notices` gives a run one notice for the steps whose notices say the
same thing, naming the steps.
"""

import os
import re
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple, NotRequired, TypedDict

from chipcompiler.utility.tool_log import LineLevel, LogMark, leveled_lines, read_log_lines

WARNING = "warning"
INFO = "info"

TARGET_DENSITY_IGNORED = "place.target_density_ignored"


class Notice(NamedTuple):
    code: str
    #: The parameter the tool decided about, and the value it had.
    param: str
    value: float
    #: The numbers of the decision, by name.
    values: dict[str, float]


class StepNotice(TypedDict):
    """A notice as the ledger keeps it."""

    code: str
    message: str
    #: ``warning`` or ``info``; a record without it is a warning.
    level: NotRequired[str]
    param: NotRequired[str]
    values: NotRequired[dict[str, float]]


class RunNotice(TypedDict):
    """The notices of one code that the steps of a run share."""

    code: str
    steps: list[str]
    message: str


def log_notices(
    log_file: str | os.PathLike | None,
    since: LogMark | None = None,
    *,
    step_name: str | None = None,
    step_dir: Path | None = None,
    workspace_dir: Path | None = None,
    started_at: float = 0,
    no_clock: bool = False,
    is_default: Callable[[str, float], bool] | None = None,
) -> list[StepNotice]:
    """The notices of a step log after *since*; a missing or unreadable log has none.

    *is_default* says whether a parameter's value is the default nobody set. A
    notice about such a value is ``info``; any other, or without it, a warning.
    """
    lines = read_log_lines(log_file, since) or []
    notices: list[StepNotice] = []
    for notice in step_notices(lines):
        chosen = is_default is None or not is_default(notice.param, notice.value)
        notices.append(
            {
                "code": notice.code,
                "message": _MESSAGES[notice.code](notice.values, chosen=chosen),
                "level": WARNING if chosen else INFO,
                "param": notice.param,
                "values": notice.values,
            }
        )
    if step_name in {"synthesis", "cts", "sta", "drc", "antenna_check"}:
        from chipcompiler.diagnostics.degradation import degradation
        from chipcompiler.diagnostics.rules.context import StepDiagnosticContext

        context = StepDiagnosticContext(
            step_name, "", lines, [], [], workspace_dir, step_dir, no_clock=no_clock
        )
        context.load_reports(started_at)
        notices.extend(degradation(context))
    return notices


_TARGET_DENSITY_IGNORED = re.compile(
    r"target_density ([\d.]+) is smaller than utilization ([\d.]+), ignored"
)


def step_notices(lines: Iterable[str]) -> list[Notice]:
    """The recognized tool decisions in a step log, each code once."""
    notices: dict[str, Notice] = {}
    for line in leveled_lines(lines):
        if line.level is not LineLevel.WARNING:
            continue
        match = _TARGET_DENSITY_IGNORED.search(line.text)
        if match is not None:
            target = float(match.group(1))
            notices.setdefault(
                TARGET_DENSITY_IGNORED,
                Notice(
                    TARGET_DENSITY_IGNORED,
                    "place.target_density",
                    target,
                    {"target": target, "utilization": round(float(match.group(2)), 3)},
                ),
            )
    return list(notices.values())


def run_notices(steps: Iterable[tuple[str, Mapping[str, Any]]]) -> list[RunNotice]:
    """What a run reports of its steps' notices: the warnings, each message once.

    *steps* pairs a step name with one of its notices, in flow order. Steps
    whose notices have the same code and message share one notice.
    """
    groups: dict[tuple[str, str], list[str]] = {}
    for name, notice in steps:
        if notice.get("level", WARNING) != WARNING:
            continue
        key = (str(notice.get("code")), str(notice.get("message")))
        groups.setdefault(key, []).append(name)
    return [
        {"code": code, "steps": names, "message": message}
        for (code, message), names in groups.items()
    ]


def _density_message(values: Mapping[str, float], *, chosen: bool) -> str:
    target, utilization = f"{values['target']:g}", f"{values['utilization']:.3f}"
    if not chosen:
        return (
            f"place.target_density {target} (the default) is below the design utilization "
            f"{utilization}, so DreamPlace placed at {utilization} instead."
        )
    return (
        f"place.target_density {target} is below the design utilization {utilization}, so "
        f"DreamPlace placed at {utilization} instead; set place.target_density to at least "
        f"{utilization} to choose the density."
    )


#: The message of a step's notice, by code: ``(values, *, chosen) -> message``.
_MESSAGES: dict[str, Callable[..., str]] = {
    TARGET_DENSITY_IGNORED: _density_message,
}
