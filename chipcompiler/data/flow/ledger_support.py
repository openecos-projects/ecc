"""Compatibility alias for ``chipcompiler.storage.ledger.locking``."""

import sys

from chipcompiler.storage.ledger import locking as _canonical
from chipcompiler.storage.ledger.locking import (
    _FLOW_LOCK_NAME,
    _LOCKS,
    _LOCKS_GUARD,
    FlowLedgerSnapshot,
    _lock_for,
    _path_ledger_lock,
    _reset_ledger_locks_after_fork,
    snapshot_existing_flow_ledger,
)

__all__ = [
    "FlowLedgerSnapshot",
    "_FLOW_LOCK_NAME",
    "_LOCKS",
    "_LOCKS_GUARD",
    "_lock_for",
    "_path_ledger_lock",
    "_reset_ledger_locks_after_fork",
    "snapshot_existing_flow_ledger",
]

sys.modules[__name__] = _canonical
