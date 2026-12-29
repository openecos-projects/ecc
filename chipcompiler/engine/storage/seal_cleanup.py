"""Compatibility alias for ``chipcompiler.storage.generation.cleanup``."""

import sys

from chipcompiler.storage.generation import cleanup as _canonical
from chipcompiler.storage.generation.cleanup import (
    _LIBC_RENAMEAT2,
    StagingDirSnapshot,
    StagingFileSnapshot,
    cleanup_sealed_assembly,
    os,
    quiesce_staging_tree,
    rename_dir_noreplace,
    scan_verified_staging_tree,
    verify_src_fd_unchanged,
    verify_staging_tree_consistent,
)

__all__ = [
    "StagingDirSnapshot",
    "StagingFileSnapshot",
    "_LIBC_RENAMEAT2",
    "cleanup_sealed_assembly",
    "os",
    "quiesce_staging_tree",
    "rename_dir_noreplace",
    "scan_verified_staging_tree",
    "verify_src_fd_unchanged",
    "verify_staging_tree_consistent",
]

sys.modules[__name__] = _canonical
