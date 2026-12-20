"""Compatibility alias for ``chipcompiler.storage.generation.seal``."""

import sys

from chipcompiler.storage.generation import seal as _canonical
from chipcompiler.storage.generation.seal import (
    SealedAssembly,
    build_sealed_assembly,
    cleanup_sealed_assembly,
    os,
    uuid,
)

__all__ = ["SealedAssembly", "build_sealed_assembly", "cleanup_sealed_assembly", "os", "uuid"]

sys.modules[__name__] = _canonical
