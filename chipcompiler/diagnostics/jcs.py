"""Compatibility exports for the original Python API."""

from chipcompiler.diagnostics.core.jcs import (
    MAX_SAFE_INTEGER,
    _format_jcs_number,
    _jcs_escape_string,
    compute_diagnostic_fingerprint,
    compute_security_digest_jcs,
    jcs_canonicalize,
)

__all__ = [
    "MAX_SAFE_INTEGER",
    "_format_jcs_number",
    "_jcs_escape_string",
    "compute_diagnostic_fingerprint",
    "compute_security_digest_jcs",
    "jcs_canonicalize",
]
