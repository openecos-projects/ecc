"""ADR-D7 Single Strict 7-Field Version Probe Contract (Alpha Direct Cut).

Strips redundant aliases (`ecc`, `build_commit`, `cli_contract`, `tools`) from
`ecc version --json`; exposes four independent version axes:
`version`, `cli_protocol_version`, `workspace_schema_version`, `pdk_schema`.
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib import import_module, metadata

UNKNOWN_VERSION = "unknown"
RUNTIME_LABEL = "ECC CLI"
VERSION_SCHEMA = 2
CLI_PROTOCOL_VERSION = 2
WORKSPACE_SCHEMA_VERSION = 3
PDK_SCHEMA = "ics55-v2"
SUPPORTED_PDK_PROFILES: tuple[str, ...] = (
    "ics55-9t-lite",
    "ics55-9t-standard",
    "ics55-9t-full",
)


def distribution_version(distribution: str, fallback: str | None = None) -> str:
    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return fallback or UNKNOWN_VERSION


def build_identity() -> tuple[str | None, str | None]:
    """Return the (commit, yyyymmdd) pair CI stamps into packaged bundles."""
    try:
        build_info = import_module("chipcompiler._build_info")
    except ImportError:
        return None, None
    return build_info.BUILD_COMMIT, build_info.BUILD_DATE


def ecc_version() -> str:
    try:
        from chipcompiler import __version__
    except ImportError:
        fallback = None
    else:
        fallback = __version__
    return distribution_version("ecc", fallback=fallback)


def version_payload() -> dict[str, int | str | list[str]]:
    """Return the strict 7-field ADR-D7 `ecc version --json` payload."""
    build_commit, _build_date = build_identity()
    return {
        "schema_version": VERSION_SCHEMA,
        "version": ecc_version(),
        "commit": build_commit or UNKNOWN_VERSION,
        "cli_protocol_version": CLI_PROTOCOL_VERSION,
        "workspace_schema_version": WORKSPACE_SCHEMA_VERSION,
        "pdk_schema": PDK_SCHEMA,
        "supported_pdk_profiles": list(SUPPORTED_PDK_PROFILES),
    }


def root_version_line() -> str:
    return f"ecc {ecc_version()}"


def version_text(payload: Mapping[str, object], tools: Mapping[str, str]) -> str:
    tool_lines = tuple(f"{name} {version}" for name, version in tools.items())
    return "\n".join(
        (
            f"ecc {payload.get('version', UNKNOWN_VERSION)}",
            f"dreamplace {distribution_version('ecc-dreamplace')}",
            f"ecc_tools {distribution_version('ecc-tools-bin')}",
            f"runtime {RUNTIME_LABEL}",
            *tool_lines,
        )
    )
