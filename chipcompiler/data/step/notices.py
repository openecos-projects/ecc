"""Compatibility exports for the original Python API."""

from chipcompiler.compat.step import log_notices, run_notices, step_notices
from chipcompiler.data.step.notice_types import (
    INFO,
    TARGET_DENSITY_IGNORED,
    WARNING,
    Notice,
    RunNotice,
    StepNotice,
)

__all__ = [
    "INFO",
    "Notice",
    "RunNotice",
    "StepNotice",
    "TARGET_DENSITY_IGNORED",
    "WARNING",
    "log_notices",
    "run_notices",
    "step_notices",
]
