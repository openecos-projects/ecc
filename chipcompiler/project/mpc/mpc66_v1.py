"""Compatibility alias for ``chipcompiler.project.records.mpc.mpc66_v1``."""

import sys

from chipcompiler.project.records.mpc import mpc66_v1 as _canonical
from chipcompiler.project.records.mpc.mpc66_v1 import (
    _CELL_NAME,
    _MAX_MACRO_BYTES,
    Mpc66V1Adapter,
    _merge_macro_metadata,
    _reject_json_constant,
    _resolve_root,
    _select_macro,
    _valid_cell,
)

__all__ = [
    "Mpc66V1Adapter",
    "_CELL_NAME",
    "_MAX_MACRO_BYTES",
    "_merge_macro_metadata",
    "_reject_json_constant",
    "_resolve_root",
    "_select_macro",
    "_valid_cell",
]

sys.modules[__name__] = _canonical
