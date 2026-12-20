"""Compatibility alias for ``chipcompiler.storage.artifacts.handshake``."""

import sys

from chipcompiler.storage.artifacts import handshake as _canonical
from chipcompiler.storage.artifacts.handshake import (
    REQ_FILE,
    RSP_FILE,
    SCHEMA_VERSION,
    HandshakeError,
    clear_response,
    link_requires_committed_verification,
    load_request,
    load_response,
    load_verified_response,
    resolve_verified_upstream_artifact,
    resolve_verified_upstream_directory,
    serialize_response,
    write_request,
    write_response,
    write_text_atomic,
)

__all__ = [
    "HandshakeError",
    "REQ_FILE",
    "RSP_FILE",
    "SCHEMA_VERSION",
    "clear_response",
    "link_requires_committed_verification",
    "load_request",
    "load_response",
    "load_verified_response",
    "resolve_verified_upstream_artifact",
    "resolve_verified_upstream_directory",
    "serialize_response",
    "write_request",
    "write_response",
    "write_text_atomic",
]

sys.modules[__name__] = _canonical
