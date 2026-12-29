"""Compatibility exports for the original Python API."""

from chipcompiler.analysis.diagnostics.origin import (
    harden_export,
    missing_upstream,
    reported_tool_error,
    tool_error,
)
from chipcompiler.diagnostics.core.model import (
    StepDiagnosticError,
    StructuredStepError,
    make_action,
)

__all__ = [
    "StepDiagnosticError",
    "StructuredStepError",
    "harden_export",
    "make_action",
    "missing_upstream",
    "reported_tool_error",
    "tool_error",
]
