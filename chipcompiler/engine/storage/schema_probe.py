"""Compatibility alias for ``chipcompiler.storage.schema``."""

import sys

from chipcompiler.storage import schema as _canonical
from chipcompiler.storage.schema import (
    SUPPORTED_FLOW_SCHEMA_VERSIONS,
    SchemaProbeReport,
    assert_workspace_schema_compatible_readonly,
    probe_workspace_schema_readonly,
)

__all__ = [
    "SUPPORTED_FLOW_SCHEMA_VERSIONS",
    "SchemaProbeReport",
    "assert_workspace_schema_compatible_readonly",
    "probe_workspace_schema_readonly",
]

sys.modules[__name__] = _canonical
