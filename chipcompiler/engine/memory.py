"""Compatibility alias for ``chipcompiler.runtime.supervisor.memory``."""

import sys

from chipcompiler.runtime.supervisor import memory as _canonical
from chipcompiler.runtime.supervisor.memory import (
    MemoryStatus,
    Path,
    get_process_rss_mb,
    read_memory_status,
)

__all__ = ["MemoryStatus", "Path", "get_process_rss_mb", "read_memory_status"]

sys.modules[__name__] = _canonical
