"""Compatibility alias for ``chipcompiler.storage.artifacts.stale``."""

import sys

from chipcompiler.storage.artifacts import stale as _canonical
from chipcompiler.storage.artifacts.stale import (
    ChangedInput,
    StaleStep,
    stale_steps,
)

__all__ = ["ChangedInput", "StaleStep", "stale_steps"]

sys.modules[__name__] = _canonical
