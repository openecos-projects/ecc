"""Compatibility exports for the original Python API."""

from chipcompiler.analysis.diagnostics.degradation import StepDiagnosticContext, degradation
from chipcompiler.data.step.notice_types import StepNotice
from chipcompiler.utility.json import finite_number

__all__ = [
    "StepDiagnosticContext",
    "StepNotice",
    "degradation",
    "finite_number",
]
