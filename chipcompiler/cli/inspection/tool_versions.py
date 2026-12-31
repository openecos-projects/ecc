"""Resolved environment tool versions for `ecc version`.

Unlike the bundle versions in :mod:`chipcompiler.cli.core.version_info`
(pure package metadata), these helpers resolve each tool the way the flow
does and query the binary, so the output reflects the environment actually
in use. Tools that cannot report a version still report their presence.
"""

import subprocess

NOT_INSTALLED = "not installed"
UNKNOWN = "unknown"
VERSION_QUERY_TIMEOUT = 5


def _query(command: list[str], env: dict[str, str] | None = None) -> str:
    """Run a version query and return its trimmed output or an empty string on failure."""
    try:
        result = subprocess.run(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=VERSION_QUERY_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.decode("utf-8", errors="replace").strip()


def yosys_version() -> str:
    from chipcompiler.tools.yosys.utility import (
        extract_yosys_version_token,
        get_yosys_command,
        get_yosys_runtime,
    )

    if not get_yosys_command():
        return NOT_INSTALLED
    yosys_cmd, yosys_env = get_yosys_runtime()
    output = _query(yosys_cmd + ["-V"], yosys_env)
    if not output:
        return UNKNOWN
    return extract_yosys_version_token(output) or UNKNOWN


def placeopt_version() -> str:
    from chipcompiler.tools.ecc_placeopt.utility import find_placeopt_binary, query_version

    binary = find_placeopt_binary()
    if binary is None:
        return NOT_INSTALLED
    try:
        return query_version(binary) or UNKNOWN
    except (OSError, ValueError):
        return UNKNOWN


def klayout_version() -> str:
    from chipcompiler.cli.core.version_info import distribution_version
    from chipcompiler.tools.klayout_tool.utility import is_eda_exist

    if not is_eda_exist():
        return NOT_INSTALLED
    return distribution_version("klayout")


def kepler_formal_version() -> str:
    from chipcompiler.tools.kepler_formal.utility import get_kepler_formal_runtime

    command, env = get_kepler_formal_runtime()
    if not command:
        return NOT_INSTALLED
    output = _query(command + ["--version"], env)
    return output.splitlines()[0].strip() if output else UNKNOWN


def tool_versions() -> dict[str, str]:
    return {
        "yosys": yosys_version(),
        "placeopt": placeopt_version(),
        "klayout": klayout_version(),
        "kepler_formal": kepler_formal_version(),
    }
