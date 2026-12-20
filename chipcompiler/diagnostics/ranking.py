"""Compatibility exports for the original Python API."""

from chipcompiler.diagnostics.core.ranking import (
    _D5_FATAL_CODES,
    CONFIDENCE_RANK,
    SCOPE_RANK,
    SEVERITY_RANK,
    RankedDiagnostics,
    _source_priority,
    rank_diagnostics,
)

__all__ = [
    "CONFIDENCE_RANK",
    "RankedDiagnostics",
    "SCOPE_RANK",
    "SEVERITY_RANK",
    "_D5_FATAL_CODES",
    "_source_priority",
    "rank_diagnostics",
]
