"""Compatibility alias for ``chipcompiler.storage.ledger.options``."""

import sys

from chipcompiler.storage.ledger import options as _canonical
from chipcompiler.storage.ledger.options import (
    CLOCK_TREE_KEY,
    GEOMETRY_KEY,
    OPTIONS_KEY,
    SNAPSHOT_KEY,
    clock_tree_requested,
    geometry_snapshot_codec,
    geometry_snapshot_requested,
    keep_step_data,
    skip_display_plots_requested,
    sync_flow_options_projection,
)

__all__ = [
    "CLOCK_TREE_KEY",
    "GEOMETRY_KEY",
    "OPTIONS_KEY",
    "SNAPSHOT_KEY",
    "clock_tree_requested",
    "geometry_snapshot_codec",
    "geometry_snapshot_requested",
    "keep_step_data",
    "skip_display_plots_requested",
    "sync_flow_options_projection",
]

sys.modules[__name__] = _canonical
