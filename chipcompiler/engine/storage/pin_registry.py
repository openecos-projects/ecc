"""Compatibility alias for ``chipcompiler.storage.generation.pins``."""

import sys

from chipcompiler.storage.generation import pins as _canonical
from chipcompiler.storage.generation.pins import (
    ReaderPin,
    ReaderPinRegistry,
    os,
)

__all__ = ["ReaderPin", "ReaderPinRegistry", "os"]

sys.modules[__name__] = _canonical
