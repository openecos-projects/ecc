"""Fork-safe ledger locks and rollback snapshots (R14-F06 / R17-04)."""

import json
import logging
import os
import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_LOCKS: dict[tuple[int, str], threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_FLOW_LOCK_NAME = ".flow.lock"


def _reset_ledger_locks_after_fork() -> None:
    global _LOCKS_GUARD, _LOCKS
    _LOCKS_GUARD = threading.Lock()
    _LOCKS = {}


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_ledger_locks_after_fork)


def _lock_for(path) -> threading.RLock:
    key = (os.getpid(), str(path))
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


@contextmanager
def _path_ledger_lock(path, *, blocking: bool = True):
    """Hold BOTH in-process RLock and cross-process ``home/.flow.lock`` flock (R14-F06/F07)."""
    from chipcompiler.storage.generation.lock import cross_process_file_lock, thread_lock

    with thread_lock(_lock_for(path), blocking=blocking):
        parent = Path(path).parent
        if parent.is_dir() and not parent.is_symlink():
            with cross_process_file_lock(parent, _FLOW_LOCK_NAME, blocking=blocking):
                yield
        else:
            yield


@dataclass(frozen=True)
class FlowLedgerSnapshot:
    """Pre-save snapshot distinguishing absent vs existing flow.json (R17-04)."""

    existed: bool
    raw_bytes: bytes | None
    parsed_doc: dict[str, object] | None


def snapshot_existing_flow_ledger(flow_path: Path) -> FlowLedgerSnapshot | None:
    """Capture rollback snapshot of *flow_path* before mutation; return None on read error."""
    try:
        flow_st = os.lstat(flow_path)
    except FileNotFoundError:
        return FlowLedgerSnapshot(existed=False, raw_bytes=None, parsed_doc=None)
    except OSError:
        logger.exception("Failed to inspect existing flow ledger %s before save", flow_path)
        return None
    if stat.S_ISLNK(flow_st.st_mode) or not stat.S_ISREG(flow_st.st_mode):
        logger.error("Refusing to overwrite non-regular flow ledger: %s", flow_path)
        return None
    try:
        raw_bytes = flow_path.read_bytes()
    except OSError:
        logger.exception("Failed to snapshot existing flow ledger %s before save", flow_path)
        return None
    parsed_doc: dict[str, object] | None = None
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(parsed, dict):
            parsed_doc = parsed
    except (ValueError, UnicodeDecodeError):
        parsed_doc = None
    return FlowLedgerSnapshot(existed=True, raw_bytes=raw_bytes, parsed_doc=parsed_doc)
