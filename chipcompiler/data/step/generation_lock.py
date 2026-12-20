"""Compatibility alias for ``chipcompiler.storage.generation.lock``."""

import sys

from chipcompiler.storage.generation import lock as _canonical
from chipcompiler.storage.generation.lock import (
    HEAD_NAME,
    MANIFEST_NAME,
    STEP_LOCKS_DIR_NAME,
    STEP_STORE_LOCK_NAME,
    STORE_LOCK_NAME,
    _current_thread_depths,
    _open_step_lock_fd,
    _raise_dir_open_error,
    cross_process_file_lock,
    ensure_no_symlink_components,
    ensure_subdir_nofollow,
    generation_store_lock,
    normalize_artifact_relpath,
    open_dir_nofollow,
    os,
    rmtree_in_dir_fd,
    snapshot_tree_inodes,
    validate_single_component,
    verify_dir_fd_identity,
)

__all__ = [
    "HEAD_NAME",
    "MANIFEST_NAME",
    "STEP_LOCKS_DIR_NAME",
    "STEP_STORE_LOCK_NAME",
    "STORE_LOCK_NAME",
    "_current_thread_depths",
    "_open_step_lock_fd",
    "_raise_dir_open_error",
    "cross_process_file_lock",
    "ensure_no_symlink_components",
    "ensure_subdir_nofollow",
    "generation_store_lock",
    "normalize_artifact_relpath",
    "open_dir_nofollow",
    "os",
    "rmtree_in_dir_fd",
    "snapshot_tree_inodes",
    "validate_single_component",
    "verify_dir_fd_identity",
]

sys.modules[__name__] = _canonical
