"""Compatibility alias for ``chipcompiler.storage.generation.nfs``."""

import sys

from chipcompiler.storage.generation import nfs as _canonical
from chipcompiler.storage.generation.nfs import (
    PINS_DIR_NAME,
    UNCERTAIN_DIR_NAME,
    GenerationCommitError,
    NfsCapabilityReport,
    os,
    probe_nfs_lock_capability,
)

__all__ = [
    "GenerationCommitError",
    "NfsCapabilityReport",
    "PINS_DIR_NAME",
    "UNCERTAIN_DIR_NAME",
    "os",
    "probe_nfs_lock_capability",
]

sys.modules[__name__] = _canonical
