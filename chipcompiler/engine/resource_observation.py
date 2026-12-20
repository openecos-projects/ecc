"""Compatibility alias for ``chipcompiler.runtime.supervisor.observation``."""

import sys

from chipcompiler.runtime.supervisor import observation as _canonical
from chipcompiler.runtime.supervisor.observation import (
    _CGROUP,
    _INTERVAL_SECONDS,
    _PROC,
    ResourceObservation,
    _Pressure,
    _stat,
    boot_id,
    classify_kill_oom,
    host_id,
    new_attempt_id,
    start_observation,
)

__all__ = [
    "ResourceObservation",
    "_CGROUP",
    "_INTERVAL_SECONDS",
    "_PROC",
    "_Pressure",
    "_stat",
    "boot_id",
    "classify_kill_oom",
    "host_id",
    "new_attempt_id",
    "start_observation",
]

sys.modules[__name__] = _canonical
