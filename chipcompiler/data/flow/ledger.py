"""Compatibility alias for ``chipcompiler.storage.ledger.writer``."""

import sys

from chipcompiler.storage.ledger import writer as _canonical
from chipcompiler.storage.ledger.writer import (
    _FLOW_LOCK_NAME,
    _LOCKS,
    _LOCKS_GUARD,
    _VALID_TRANSITIONS,
    _lock_for,
    _path_ledger_lock,
    _reset_ledger_locks_after_fork,
    clear_flow_states,
    commit_step_generation_pointer,
    invalidate_step_and_suffix,
    ledger_lock,
    os,
    reset_step_record,
    save_ledger,
    set_flow_state,
    validate_transition,
    write_recovered_ledger,
)

__all__ = [
    "_FLOW_LOCK_NAME",
    "_LOCKS",
    "_LOCKS_GUARD",
    "_VALID_TRANSITIONS",
    "_lock_for",
    "_path_ledger_lock",
    "_reset_ledger_locks_after_fork",
    "clear_flow_states",
    "commit_step_generation_pointer",
    "invalidate_step_and_suffix",
    "ledger_lock",
    "os",
    "reset_step_record",
    "save_ledger",
    "set_flow_state",
    "validate_transition",
    "write_recovered_ledger",
]

sys.modules[__name__] = _canonical
