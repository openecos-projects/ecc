"""Project MPC contracts shared by init, manifests, and workspace specs."""

from .registry import (
    load_init_mpc,
    resolve_init_mpc_adapter,
    resolve_manifest_mpc_adapter,
    resolve_workspace_mpc_adapter,
    validate_manifest_mpc,
)
from .types import (
    LEGACY_SPEC_CONTRACT_VERSION,
    MPC66_V1_CONTRACT_VERSION,
    MPC66_V1_INTERFACE,
    MpcAdapter,
    MpcInitError,
    MpcValidationIssue,
)

__all__ = [
    "LEGACY_SPEC_CONTRACT_VERSION",
    "MPC66_V1_CONTRACT_VERSION",
    "MPC66_V1_INTERFACE",
    "MpcAdapter",
    "MpcInitError",
    "MpcValidationIssue",
    "load_init_mpc",
    "resolve_init_mpc_adapter",
    "resolve_manifest_mpc_adapter",
    "resolve_workspace_mpc_adapter",
    "validate_manifest_mpc",
]
