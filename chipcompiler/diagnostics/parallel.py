"""Compatibility exports for the original Python API."""

from chipcompiler.diagnostics.core.findings import finding
from chipcompiler.diagnostics.core.model import ActionTier, DiagnosticRecord, make_action
from chipcompiler.diagnostics.core.parallel import CHECKERS, GENERIC, UPSTREAM, checker_roots

__all__ = [
    "ActionTier",
    "CHECKERS",
    "DiagnosticRecord",
    "GENERIC",
    "UPSTREAM",
    "checker_roots",
    "finding",
    "make_action",
]
