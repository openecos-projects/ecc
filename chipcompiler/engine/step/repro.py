"""Compatibility alias for ``chipcompiler.runtime.supervisor.repro``."""

import sys

from chipcompiler.runtime.supervisor import repro as _canonical
from chipcompiler.runtime.supervisor.repro import (
    _LOCKED_ENV_KEYS,
    _REPRO_SCHEMA_PATH,
    _REQUIRED_REPRO_KEYS,
    _REQUIRED_RUNTIME_KEYS,
    _assert_sandbox_isolated,
    _is_path_inside,
    _snapshot_workspace_state,
    _validate_and_expand_token,
    _validate_repro_manifest,
    _verify_declared_input_files,
    find_repro_manifest,
    run_repro,
)

__all__ = [
    "_LOCKED_ENV_KEYS",
    "_REPRO_SCHEMA_PATH",
    "_REQUIRED_REPRO_KEYS",
    "_REQUIRED_RUNTIME_KEYS",
    "_assert_sandbox_isolated",
    "_is_path_inside",
    "_snapshot_workspace_state",
    "_validate_and_expand_token",
    "_validate_repro_manifest",
    "_verify_declared_input_files",
    "find_repro_manifest",
    "run_repro",
]

sys.modules[__name__] = _canonical
