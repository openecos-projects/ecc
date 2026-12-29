"""Lazy Python entry points for step diagnostics.

Importing persisted step contracts must not initialize report readers. Only
external calls through the old data.step API need these bindings.
"""

import os
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from chipcompiler.data.step.failure_types import Cause, FailureKind, StepFailure
from chipcompiler.data.step.notice_types import Notice, RunNotice, StepNotice
from chipcompiler.diagnostics.core.model import StructuredStepError
from chipcompiler.utility.tool_log import LeveledLine, LogMark


def recognize_cause(
    message: str,
    lines: list[str],
    leveled: list[LeveledLine],
    *,
    step_name: str | None = None,
    workspace_dir: Path | None = None,
    step_dir: Path | None = None,
    started_at: float = 0,
    no_clock: bool = False,
    resource_observation: Mapping[str, object] | None = None,
) -> Cause | None:
    from chipcompiler.analysis.diagnostics.causes import recognize_cause as invoke

    return invoke(
        message,
        lines,
        leveled,
        step_name=step_name,
        workspace_dir=workspace_dir,
        step_dir=step_dir,
        started_at=started_at,
        no_clock=no_clock,
        resource_observation=resource_observation,
    )


def missing_input_error(missing: str, message: str) -> StructuredStepError:
    from chipcompiler.analysis.diagnostics.causes import missing_input_error as invoke

    return invoke(missing, message)


def step_failure(
    kind: FailureKind,
    message: str,
    *,
    log_file: str | os.PathLike | None,
    workspace_dir: str | os.PathLike,
    log_since: LogMark | None = None,
    resource_observation: Mapping[str, object] | None = None,
    substage: str | None = None,
    step_name: str | None = None,
    step_dir: Path | None = None,
    started_at: float = 0,
    no_clock: bool = False,
    structured_error: Mapping[str, object] | None = None,
) -> StepFailure:
    from chipcompiler.analysis.diagnostics.failure import step_failure as invoke

    return invoke(
        kind,
        message,
        log_file=log_file,
        workspace_dir=workspace_dir,
        log_since=log_since,
        resource_observation=resource_observation,
        substage=substage,
        step_name=step_name,
        step_dir=step_dir,
        started_at=started_at,
        no_clock=no_clock,
        structured_error=structured_error,
    )


def checklist_gate_failure(
    prerequisite: Mapping[str, Any],
    *,
    blocked_step: str | None = None,
    downstream_steps: list[str] | None = None,
    workspace_dir: str | os.PathLike | None = None,
) -> StepFailure:
    from chipcompiler.analysis.diagnostics.failure import checklist_gate_failure as invoke

    return invoke(
        prerequisite,
        blocked_step=blocked_step,
        downstream_steps=downstream_steps,
        workspace_dir=workspace_dir,
    )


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
    from chipcompiler.analysis.diagnostics.notices import log_notices as invoke

    return invoke(
        log_file,
        since,
        step_name=step_name,
        step_dir=step_dir,
        workspace_dir=workspace_dir,
        started_at=started_at,
        no_clock=no_clock,
        is_default=is_default,
    )


def step_notices(lines: Iterable[str]) -> list[Notice]:
    from chipcompiler.analysis.diagnostics.notices import step_notices as invoke

    return invoke(lines)


def run_notices(steps: Iterable[tuple[str, Mapping[str, Any]]]) -> list[RunNotice]:
    from chipcompiler.analysis.diagnostics.notices import run_notices as invoke

    return invoke(steps)
