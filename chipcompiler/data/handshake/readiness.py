"""Compatibility alias for ``chipcompiler.storage.artifacts.readiness``."""

import sys

from chipcompiler.storage.artifacts import readiness as _canonical
from chipcompiler.storage.artifacts.readiness import (
    ParasiticsSource,
    analysis_available,
    input_design_states,
    missing_design_data,
    parasitics_source,
    power_source,
    published_upstream,
)

__all__ = [
    "ParasiticsSource",
    "analysis_available",
    "input_design_states",
    "missing_design_data",
    "parasitics_source",
    "power_source",
    "published_upstream",
]

sys.modules[__name__] = _canonical
