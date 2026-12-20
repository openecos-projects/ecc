"""Compatibility alias for ``chipcompiler.runtime.supervisor.validation``."""

import sys

from chipcompiler.runtime.supervisor import validation as _canonical
from chipcompiler.runtime.supervisor.validation import (
    _CACHED_TOOL_RESULT_VALIDATOR,
    _PR_GET_DUMPABLE,
    _PR_SET_DUMPABLE,
    _RAW_CRASH_MAGIC,
    _RAW_CRASH_STRUCT,
    _SIGNAL_NAMES,
    _TOOL_RESULT_SCHEMA_PATH,
    CleanupBudget,
    CoreDumpPolicyStatus,
    InvocationReport,
    InvocationSpec,
    _child_preexec_setup,
    _enforce_pr_set_dumpable_zero,
    _get_tool_result_validator,
    _hash_file_sha256,
    _redact_argv,
    _validate_tool_result_file,
    _validate_tool_result_structure,
    _write_json_atomic,
    compute_tool_binary_sha256,
    decode_raw_crash_bytes,
    decode_raw_crash_record,
    inspect_core_dump_policy,
)

__all__ = [
    "CleanupBudget",
    "CoreDumpPolicyStatus",
    "InvocationReport",
    "InvocationSpec",
    "_CACHED_TOOL_RESULT_VALIDATOR",
    "_PR_GET_DUMPABLE",
    "_PR_SET_DUMPABLE",
    "_RAW_CRASH_MAGIC",
    "_RAW_CRASH_STRUCT",
    "_SIGNAL_NAMES",
    "_TOOL_RESULT_SCHEMA_PATH",
    "_child_preexec_setup",
    "_enforce_pr_set_dumpable_zero",
    "_get_tool_result_validator",
    "_hash_file_sha256",
    "_redact_argv",
    "_validate_tool_result_file",
    "_validate_tool_result_structure",
    "_write_json_atomic",
    "compute_tool_binary_sha256",
    "decode_raw_crash_bytes",
    "decode_raw_crash_record",
    "inspect_core_dump_policy",
]

sys.modules[__name__] = _canonical
