"""Compatibility exports for the original Python API."""

from chipcompiler.analysis.diagnostics.origin import tool_error
from chipcompiler.compat.native import check_native_inputs
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility import json_read

__all__ = [
    "EccStep",
    "Workspace",
    "check_native_inputs",
    "json_read",
    "tool_error",
]
