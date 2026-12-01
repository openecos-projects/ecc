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
"""

import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple, TypedDict

from chipcompiler.utility.tool_log import LineLevel, leveled_lines


class Notice(NamedTuple):
    code: str
    message: str


class StepNotice(TypedDict):
    """A notice as the ledger keeps it."""

    code: str
    message: str


def log_notices(log_file: str | os.PathLike | None) -> list[StepNotice]:
    """The notices of a step log; a missing or unreadable log has none."""
    if not log_file:
        return []
    try:
        text = Path(log_file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [
        {"code": notice.code, "message": notice.message}
        for notice in step_notices(text.splitlines())
    ]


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
            target, utilization = match.group(1), f"{float(match.group(2)):.3f}"
            notices.setdefault(
                "place.target_density_ignored",
                Notice(
                    "place.target_density_ignored",
                    f"place.target_density {target} is below the design utilization "
                    f"{utilization}, so DreamPlace placed at {utilization} instead; set "
                    f"place.target_density to at least {utilization} to choose the density.",
                ),
            )
    return list(notices.values())
