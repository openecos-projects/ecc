"""ADR-D7 Single Strict 7-Field Version Probe Contract (Alpha Direct Cut).

Strips redundant aliases (`ecc`, `build_commit`, `cli_contract`, `tools`) from
`ecc version --json`; exposes four independent version axes:
`version`, `cli_protocol_version`, `workspace_schema_version`, `pdk_schema`.
"""

from collections.abc import Mapping
from importlib import metadata

from chipcompiler.utility import version as _version
from chipcompiler.utility.version import (
    CLI_PROTOCOL_VERSION,
    PDK_SCHEMA,
    RUNTIME_LABEL,
    SUPPORTED_PDK_PROFILES,
    UNKNOWN_VERSION,
    VERSION_SCHEMA,
    WORKSPACE_SCHEMA_VERSION,
)

__all__ = [
    "CLI_PROTOCOL_VERSION",
    "PDK_SCHEMA",
    "RUNTIME_LABEL",
    "SUPPORTED_PDK_PROFILES",
    "UNKNOWN_VERSION",
    "VERSION_SCHEMA",
    "WORKSPACE_SCHEMA_VERSION",
    "build_identity",
    "distribution_version",
    "ecc_version",
    "metadata",
    "root_version_line",
    "version_payload",
    "version_text",
]


def distribution_version(distribution: str, fallback: str | None = None) -> str:
    return _version.distribution_version(
        distribution, fallback=fallback, version_reader=metadata.version
    )


def build_identity() -> tuple[str | None, str | None]:
    """Return the (commit, yyyymmdd) pair CI stamps into packaged bundles."""
    return _version.build_identity()


def ecc_version() -> str:
    return _version.ecc_version(dist_version_fn=distribution_version)


def version_payload() -> dict[str, int | str | list[str]]:
    """Return the strict 7-field ADR-D7 `ecc version --json` payload."""
    return _version.version_payload(ecc_version_fn=ecc_version, build_identity_fn=build_identity)


def root_version_line() -> str:
    return _version.root_version_line(ecc_version_fn=ecc_version)


def version_text(payload: Mapping[str, object], tools: Mapping[str, str]) -> str:
    return _version.version_text(payload, tools, dist_version_fn=distribution_version)
