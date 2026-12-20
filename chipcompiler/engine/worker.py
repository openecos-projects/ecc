"""Compatibility alias for ``chipcompiler.runtime.worker.process``."""

import sys

from chipcompiler.runtime.worker import process as _canonical
from chipcompiler.runtime.worker.process import (
    _POLL_SECONDS,
    _PROC_ROOT,
    _TERMINATE_TIMEOUT_SECONDS,
    _linux_process_group_has_live_members,
    _parent_death_watchdog,
    _process_group_exists,
    _signal_process_group,
    _start_parent_death_watchdog,
    _stop_parent_death_watchdog,
    arm_parent_death_signal,
    os,
    poll_until_exit,
    read_result,
    spawn,
    subprocess,
    terminate_process_group,
    worker_command,
    worker_main,
    write_result_atomic,
)

__all__ = [
    "_POLL_SECONDS",
    "_PROC_ROOT",
    "_TERMINATE_TIMEOUT_SECONDS",
    "_linux_process_group_has_live_members",
    "_parent_death_watchdog",
    "_process_group_exists",
    "_signal_process_group",
    "_start_parent_death_watchdog",
    "_stop_parent_death_watchdog",
    "arm_parent_death_signal",
    "os",
    "poll_until_exit",
    "read_result",
    "spawn",
    "subprocess",
    "terminate_process_group",
    "worker_command",
    "worker_main",
    "write_result_atomic",
]

sys.modules[__name__] = _canonical
