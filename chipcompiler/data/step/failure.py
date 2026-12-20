"""Compatibility exports for the original Python API."""

from chipcompiler.compat.step import checklist_gate_failure, step_failure
from chipcompiler.data.step.failure_types import (
    _FATAL_SIGNAL_BY_CODE,
    _FATAL_SIGNAL_PATTERNS,
    _KILLED_RE,
    _NON_NEGATIVE_EXIT_RE,
    FailureEvidence,
    FailureKind,
    StepFailure,
    confirmed_fatal_signal,
    was_killed,
)
from chipcompiler.diagnostics.core.model import RemediationAction, StructuredStepError, make_action

__all__ = [
    "FailureEvidence",
    "FailureKind",
    "RemediationAction",
    "StepFailure",
    "StructuredStepError",
    "_FATAL_SIGNAL_BY_CODE",
    "_FATAL_SIGNAL_PATTERNS",
    "_KILLED_RE",
    "_NON_NEGATIVE_EXIT_RE",
    "checklist_gate_failure",
    "confirmed_fatal_signal",
    "make_action",
    "step_failure",
    "was_killed",
]
