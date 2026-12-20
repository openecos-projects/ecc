"""Compatibility exports for the original Python API."""

from chipcompiler.analysis.diagnostics.context import StepDiagnosticContext
from chipcompiler.analysis.diagnostics.patterns import Pattern, _suggested_core_util, diagnosed
from chipcompiler.data.step.failure_types import Cause, FailureKind
from chipcompiler.diagnostics.core.model import ActionTier, make_action
from chipcompiler.utility.json import finite_number

__all__ = [
    "ActionTier",
    "Cause",
    "FailureKind",
    "Pattern",
    "StepDiagnosticContext",
    "_suggested_core_util",
    "diagnosed",
    "finite_number",
    "make_action",
]
