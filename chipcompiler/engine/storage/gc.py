"""Compatibility alias for ``chipcompiler.storage.generation.gc``."""

import sys

from chipcompiler.storage.generation import gc as _canonical
from chipcompiler.storage.generation.gc import (
    collect_garbage_locked,
    os,
)

__all__ = ["collect_garbage_locked", "os"]

sys.modules[__name__] = _canonical
