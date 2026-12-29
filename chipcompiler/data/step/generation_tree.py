"""Compatibility alias for ``chipcompiler.storage.generation.tree``."""

import sys

from chipcompiler.storage.generation import tree as _canonical
from chipcompiler.storage.generation.tree import (
    os,
    rmtree_in_dir_fd,
    snapshot_tree_inodes,
)

__all__ = ["os", "rmtree_in_dir_fd", "snapshot_tree_inodes"]

sys.modules[__name__] = _canonical
