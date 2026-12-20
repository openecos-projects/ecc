"""Compatibility alias for ``chipcompiler.project.records.locking``."""

import sys

from chipcompiler.project.records import locking as _canonical
from chipcompiler.project.records.locking import (
    _HELD_PROJECT_LOCKS,
    MANIFEST_LOCK_FILENAME,
    _held_lock_counts,
    _transaction_root,
    flock_file,
    is_project_lock_held,
    manifest_lock,
    recover_incomplete_import_locked,
    track_project_lock,
)

__all__ = [
    "MANIFEST_LOCK_FILENAME",
    "_HELD_PROJECT_LOCKS",
    "_held_lock_counts",
    "_transaction_root",
    "flock_file",
    "is_project_lock_held",
    "manifest_lock",
    "recover_incomplete_import_locked",
    "track_project_lock",
]

sys.modules[__name__] = _canonical
