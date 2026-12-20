"""Compatibility exports for the original Python API."""

from chipcompiler.diagnostics.core.findings import Check, Checks, Scope, Severity, finding
from chipcompiler.diagnostics.core.model import (
    DiagnosticRecord,
    RemediationAction,
    build_diagnostic_record,
)

__all__ = [
    "Check",
    "Checks",
    "DiagnosticRecord",
    "RemediationAction",
    "Scope",
    "Severity",
    "build_diagnostic_record",
    "finding",
]
