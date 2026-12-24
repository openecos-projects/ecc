"""Share the bounded artifact reader and its limits with legacy callers."""

import sys

from chipcompiler.analysis.diagnostics import qor as _canonical
from chipcompiler.analysis.diagnostics.qor import (
    ENGINEERING_SNAPSHOT_MAX_BYTES,
    read_workspace_flow,
    read_workspace_qor,
)

__all__ = ["ENGINEERING_SNAPSHOT_MAX_BYTES", "read_workspace_flow", "read_workspace_qor"]

sys.modules[__name__] = _canonical
