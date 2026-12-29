"""Compatibility alias for ``chipcompiler.runtime.supervisor.managed``."""

import sys

from chipcompiler.runtime.supervisor import managed as _canonical
from chipcompiler.runtime.supervisor.managed import (
    _RAW_CRASH_MAGIC,
    _RAW_CRASH_STRUCT,
    _SIGNAL_NAMES,
    CleanupBudget,
    CoreDumpPolicyStatus,
    InvocationReport,
    InvocationSpec,
    ProcessManagedToolRunner,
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
    os,
    subprocess,
)

__all__ = [
    "CleanupBudget",
    "CoreDumpPolicyStatus",
    "InvocationReport",
    "InvocationSpec",
    "ProcessManagedToolRunner",
    "_RAW_CRASH_MAGIC",
    "_RAW_CRASH_STRUCT",
    "_SIGNAL_NAMES",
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
    "os",
    "subprocess",
]

sys.modules[__name__] = _canonical
