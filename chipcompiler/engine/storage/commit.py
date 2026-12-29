"""Compatibility alias for ``chipcompiler.storage.generation.commit``."""

import sys

from chipcompiler.storage.generation import commit as _canonical
from chipcompiler.storage.generation.commit import (
    CommitResult,
    _ledger_referenced_generations,
    build_sealed_assembly,
    cleanup_sealed_assembly,
    collect_garbage_locked,
    commit_generation_locked,
    os,
    rename_dir_noreplace,
    verify_published_generation_tree,
    write_json_in_dir_fd,
)

__all__ = [
    "CommitResult",
    "_ledger_referenced_generations",
    "build_sealed_assembly",
    "cleanup_sealed_assembly",
    "collect_garbage_locked",
    "commit_generation_locked",
    "os",
    "rename_dir_noreplace",
    "verify_published_generation_tree",
    "write_json_in_dir_fd",
]

sys.modules[__name__] = _canonical
