"""Compatibility exports for the original Python API."""

from chipcompiler.analysis.diagnostics.patterns import Pattern
from chipcompiler.analysis.diagnostics.physical import (
    COORD,
    CTS,
    FILLER,
    FLOORPLAN,
    LEGAL,
    MACRO,
    MACRO_PLACEMENT,
    PLACEMENT,
    POST,
    ROUTING,
    SITE,
    SIZER,
    SYNTHESIS,
    UTILIZATION_OVERFLOW,
)

__all__ = [
    "COORD",
    "CTS",
    "FILLER",
    "FLOORPLAN",
    "LEGAL",
    "MACRO",
    "MACRO_PLACEMENT",
    "PLACEMENT",
    "POST",
    "Pattern",
    "ROUTING",
    "SITE",
    "SIZER",
    "SYNTHESIS",
    "UTILIZATION_OVERFLOW",
]
