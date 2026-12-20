"""Compatibility exports for the original Python API."""

from chipcompiler.analysis.diagnostics.context import StepDiagnosticContext
from chipcompiler.analysis.diagnostics.patterns import Pattern, diagnosed
from chipcompiler.analysis.diagnostics.signoff import (
    _INPUTS,
    _SPEF,
    _gate_value,
    _location,
    signoff,
)
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.step.failure_types import Cause, FailureKind
from chipcompiler.diagnostics.core.model import ActionTier
from chipcompiler.utility.json import finite_number
from chipcompiler.utility.tool_log import LineLevel

__all__ = [
    "ActionTier",
    "CHECKLIST_FILENAME",
    "Cause",
    "FailureKind",
    "LineLevel",
    "Pattern",
    "StepDiagnosticContext",
    "_INPUTS",
    "_SPEF",
    "_gate_value",
    "_location",
    "diagnosed",
    "finite_number",
    "signoff",
]
