"""Compatibility alias for ``chipcompiler.project.records.mpc.registry``."""

import sys

from chipcompiler.project.records.mpc import registry as _canonical
from chipcompiler.project.records.mpc.registry import (
    _LEGACY,
    _MPC66,
    load_init_mpc,
    resolve_init_mpc_adapter,
    resolve_manifest_mpc_adapter,
    resolve_workspace_mpc_adapter,
    validate_manifest_mpc,
)

__all__ = [
    "_LEGACY",
    "_MPC66",
    "load_init_mpc",
    "resolve_init_mpc_adapter",
    "resolve_manifest_mpc_adapter",
    "resolve_workspace_mpc_adapter",
    "validate_manifest_mpc",
]

sys.modules[__name__] = _canonical
