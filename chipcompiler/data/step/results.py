"""Compatibility alias for ``chipcompiler.storage.ledger.results``."""

import sys

from chipcompiler.storage.ledger import results as _canonical
from chipcompiler.storage.ledger.results import (
    POINTER_FIELDS,
    RESULT_FIELDS,
    RUN_MARKERS,
    SCHEMA_VERSION,
    STATE_FILE,
    HeadSnapshot,
    apply_step_results,
    existing_step_generation_roots,
    is_valid_sha256_hex,
    persist_step_results,
    replace_step_results,
    restore_step_results,
    results_digest,
    step_results,
    synchronize_step_generation_pointers,
    validate_generation_pointer,
    verify_observed_heads,
    write_text_atomic,
)

__all__ = [
    "HeadSnapshot",
    "POINTER_FIELDS",
    "RESULT_FIELDS",
    "RUN_MARKERS",
    "SCHEMA_VERSION",
    "STATE_FILE",
    "apply_step_results",
    "existing_step_generation_roots",
    "is_valid_sha256_hex",
    "persist_step_results",
    "replace_step_results",
    "restore_step_results",
    "results_digest",
    "step_results",
    "synchronize_step_generation_pointers",
    "validate_generation_pointer",
    "verify_observed_heads",
    "write_text_atomic",
]

sys.modules[__name__] = _canonical
