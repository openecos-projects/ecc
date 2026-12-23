"""ADR-D7 Single Strict 7-Field Version Probe Contract (Alpha Direct Cut).

Shared low-level version metadata used by CLI, engine, diagnostics, and storage probes.
Exposes four independent version axes: ``version``, ``cli_protocol_version``,
``workspace_schema_version``, and ``pdk_schema``.
"""

import subprocess
from collections.abc import Callable, Mapping
from importlib import import_module, metadata
from pathlib import Path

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


def distribution_version(
    distribution: str,
    fallback: str | None = None,
    *,
    version_reader: Callable[[str], str] | None = None,
) -> str:
    reader = version_reader or metadata.version
    try:
        return reader(distribution)
    except metadata.PackageNotFoundError:
        return fallback or UNKNOWN_VERSION


def build_identity() -> tuple[str | None, str | None]:
    """Return the (commit, yyyymmdd) pair CI stamps into packaged bundles."""
    try:
        build_info = import_module("chipcompiler._build_info")
    except ImportError:
        return None, None
    return build_info.BUILD_COMMIT, build_info.BUILD_DATE


def ecc_version(
    *,
    dist_version_fn: Callable[[str, str | None], str] | None = None,
) -> str:
    try:
        from chipcompiler import __version__
    except ImportError:
        fallback = None
    else:
        fallback = __version__
    resolver = dist_version_fn or distribution_version
    return resolver("ecc", fallback)


def _source_commit() -> str | None:
    """Read HEAD only from the ECC checkout, including linked worktrees."""
    root = Path(__file__).resolve().parents[2]
    if not (root / ".git").exists():
        return None
    try:
        return subprocess.check_output(
            ["git", "--git-dir=.git", "rev-parse", "--verify", "HEAD"],
            cwd=root,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def build_commit(
    build_identity_fn: Callable[[], tuple[str | None, str | None]] | None = None,
) -> str | None:
    """Identify the executing ECC package, falling back only to its own checkout."""
    commit, _ = (build_identity_fn or build_identity)()
    return commit or _source_commit()


def version_payload(
    *,
    ecc_version_fn: Callable[[], str] | None = None,
    build_identity_fn: Callable[[], tuple[str | None, str | None]] | None = None,
) -> dict[str, int | str | list[str]]:
    """Return the strict 7-field ADR-D7 ``ecc version --json`` payload."""
    return {
        "schema_version": VERSION_SCHEMA,
        "version": (ecc_version_fn or ecc_version)(),
        "commit": build_commit(build_identity_fn) or UNKNOWN_VERSION,
        "cli_protocol_version": CLI_PROTOCOL_VERSION,
        "workspace_schema_version": WORKSPACE_SCHEMA_VERSION,
        "pdk_schema": PDK_SCHEMA,
        "supported_pdk_profiles": list(SUPPORTED_PDK_PROFILES),
    }


def root_version_line(*, ecc_version_fn: Callable[[], str] | None = None) -> str:
    return f"ecc {(ecc_version_fn or ecc_version)()}"


def version_text(
    payload: Mapping[str, object],
    tools: Mapping[str, str],
    *,
    dist_version_fn: Callable[[str], str] | None = None,
) -> str:
    resolver = dist_version_fn or distribution_version
    tool_lines = tuple(f"{name} {version}" for name, version in tools.items())
    return "\n".join(
        (
            f"ecc {payload.get('version', UNKNOWN_VERSION)}",
            f"dreamplace {resolver('ecc-dreamplace')}",
            f"ecc_tools {resolver('ecc-tools-bin')}",
            f"runtime {RUNTIME_LABEL}",
            *tool_lines,
        )
    )
