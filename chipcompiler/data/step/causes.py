"""Compatibility exports for the original Python API."""

from chipcompiler.compat.step import missing_input_error, recognize_cause
from chipcompiler.data.step.failure_types import Cause, FailureKind, was_killed
from chipcompiler.diagnostics.core.model import RemediationAction, StructuredStepError, make_action
from chipcompiler.diagnostics.core.pressure import classify_kill_oom

__all__ = [
    "Cause",
    "FailureKind",
    "RemediationAction",
    "StructuredStepError",
    "classify_kill_oom",
    "make_action",
    "missing_input_error",
    "recognize_cause",
    "was_killed",
]
