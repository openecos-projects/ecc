"""Compatibility exports for the original Python API."""

from chipcompiler.analysis.diagnostics import physical
from chipcompiler.analysis.diagnostics.patterns import Pattern, diagnosed
from chipcompiler.analysis.diagnostics.registry import (
    RULES,
    StepDiagnosticContext,
    StepDiagnosticRule,
    _cts,
    _cts_errors,
    _patterns,
    recognize,
)
from chipcompiler.analysis.diagnostics.signoff import signoff
from chipcompiler.data.step.failure_types import Cause

__all__ = [
    "Cause",
    "Pattern",
    "RULES",
    "StepDiagnosticContext",
    "StepDiagnosticRule",
    "_cts",
    "_cts_errors",
    "_patterns",
    "diagnosed",
    "physical",
    "recognize",
    "signoff",
]
