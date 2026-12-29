"""Compatibility alias for ``chipcompiler.runtime.protocol.canonical``."""

import sys

from chipcompiler.runtime.protocol import canonical as _canonical
from chipcompiler.runtime.protocol.canonical import (
    _CONFIDENCE_RANK,
    _TOOL_RESULT_STATUS_RANK,
    canonical_value_key,
    canonicalize_aux_mapping,
    canonicalize_merged_record,
    merge_aux_mapping,
    normalize_confidence,
)

__all__ = [
    "_CONFIDENCE_RANK",
    "_TOOL_RESULT_STATUS_RANK",
    "canonical_value_key",
    "canonicalize_aux_mapping",
    "canonicalize_merged_record",
    "merge_aux_mapping",
    "normalize_confidence",
]

sys.modules[__name__] = _canonical
