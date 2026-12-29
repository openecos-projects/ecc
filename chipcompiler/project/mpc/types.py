"""Compatibility alias for ``chipcompiler.project.records.mpc.types``."""

import sys

from chipcompiler.project.records.mpc import types as _canonical
from chipcompiler.project.records.mpc.types import (
    LEGACY_SPEC_CONTRACT_VERSION,
    LEGACY_SPEC_REL_PATH,
    MPC66_V1_CONTRACT_VERSION,
    MPC66_V1_INTERFACE,
    MPC66_V1_MACRO_JSON_REL_PATH,
    MPC66_V1_PORTS,
    MpcAdapter,
    MpcInitError,
    MpcInitOptions,
    MpcValidationIssue,
    nonempty_string,
    valid_resource_id,
    validate_workspace_fields,
)

__all__ = [
    "LEGACY_SPEC_CONTRACT_VERSION",
    "LEGACY_SPEC_REL_PATH",
    "MPC66_V1_CONTRACT_VERSION",
    "MPC66_V1_INTERFACE",
    "MPC66_V1_MACRO_JSON_REL_PATH",
    "MPC66_V1_PORTS",
    "MpcAdapter",
    "MpcInitError",
    "MpcInitOptions",
    "MpcValidationIssue",
    "nonempty_string",
    "valid_resource_id",
    "validate_workspace_fields",
]

sys.modules[__name__] = _canonical
