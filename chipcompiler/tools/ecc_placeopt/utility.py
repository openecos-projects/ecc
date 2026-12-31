"""Standalone C++20 ecc-placeopt binary discovery, runtime environment, and version helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "ECC_PLACEOPT_BINARY_ENV",
    "ECC_PLACEOPT_ROOT_ENV",
    "PlaceOptVersion",
    "find_placeopt_root",
    "get_placeopt_command",
    "get_placeopt_not_found_error",
    "get_placeopt_runtime",
    "is_eda_exist",
    "parse_placeopt_version",
    "query_placeopt_version",
]

ECC_PLACEOPT_BINARY_ENV = "ECC_PLACEOPT_BINARY"
ECC_PLACEOPT_ROOT_ENV = "CHIPCOMPILER_ECC_PLACEOPT_ROOT"
_EXECUTABLE_NAME = "ecc-placeopt"
_VERSION_QUERY_TIMEOUT_S = 5.0
_VERSION_RE = re.compile(
    r"^ecc-placeopt\s+(?P<version>[0-9A-Za-z._+-]+)"
    r"(?:\s*\((?P<commit>[0-9a-fA-F]+)?(?:,\s*(?P<rest>[^)]*))?\))?"
)


@dataclass(frozen=True)
class PlaceOptVersion:
    """Parsed metadata from ``ecc-placeopt --version``."""

    raw: str
    version: str
    commit: str = ""
    cuda: str = ""

    @property
    def major_minor_patch(self) -> tuple[int, int, int] | None:
        match = re.match(r"^(\d+)\.(\d+)\.(\d+)", self.version)
        if not match:
            return None
        return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _candidate_binaries() -> list[Path]:
    candidates: list[Path] = []

    explicit = os.environ.get(ECC_PLACEOPT_BINARY_ENV, "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())

    root = os.environ.get(ECC_PLACEOPT_ROOT_ENV, "").strip()
    if root:
        root_path = Path(root).expanduser()
        candidates.append(root_path / "bin" / _EXECUTABLE_NAME)
        candidates.append(root_path / _EXECUTABLE_NAME)

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "ecc-placeopt" / "bin" / _EXECUTABLE_NAME)

    if sys.prefix:
        candidates.append(Path(sys.prefix) / "bin" / _EXECUTABLE_NAME)

    return candidates


def get_placeopt_command() -> list[str]:
    """Resolve the ``ecc-placeopt`` executable without mutating ``os.environ``.

    Discovery order:
    1. ``ECC_PLACEOPT_BINARY``
    2. ``CHIPCOMPILER_ECC_PLACEOPT_ROOT/bin/ecc-placeopt`` (or root wrapper)
    3. Frozen PyInstaller bundle ``<_MEIPASS>/ecc-placeopt/bin/ecc-placeopt``
    4. Active Python environment ``<sys.prefix>/bin/ecc-placeopt``
    5. ``ecc-placeopt`` on ``PATH``
    """
    for candidate in _candidate_binaries():
        if _is_executable_file(candidate):
            return [str(candidate.resolve())]

    resolved = shutil.which(_EXECUTABLE_NAME)
    return [str(Path(resolved).resolve())] if resolved else []


def find_placeopt_root() -> Path | None:
    """Locate the install prefix owning the resolved ``ecc-placeopt`` binary."""
    override = os.environ.get(ECC_PLACEOPT_ROOT_ENV, "").strip()
    if override:
        root = Path(override).expanduser().resolve()
        if _is_executable_file(root / "bin" / _EXECUTABLE_NAME) or _is_executable_file(
            root / _EXECUTABLE_NAME
        ):
            return root

    command = get_placeopt_command()
    if not command:
        return None
    binary = Path(command[0]).resolve()
    if binary.parent.name == "bin":
        return binary.parent.parent
    return binary.parent


def _has_bundled_runtime(binary: Path) -> bool:
    prefix = binary.parent.parent if binary.parent.name == "bin" else binary.parent
    return (
        (prefix / "lib" / "ecc-placeopt").is_dir()
        or (prefix / "lib64" / "ecc-placeopt").is_dir()
        or (prefix / "libexec").is_dir()
    )


def get_placeopt_runtime() -> tuple[list[str], dict[str, str]]:
    """Return ``(command, env)`` for spawning ``ecc-placeopt`` safely.

    Strips loader overrides when invoking a self-contained bundled release tree
    so host/sidecar ``LD_LIBRARY_PATH`` entries cannot shadow bundled libraries.
    Also strips inherited ``ECOS_ATTEMPT_ID`` when ``ECOS_TOOL_RESULT_DIR_FD``
    is absent so ``ecc-placeopt`` >= 0.2.0 does not require an unconfigured
    SPI v1 managed result-directory FD.
    """
    command = get_placeopt_command()
    env = os.environ.copy()
    if command and _has_bundled_runtime(Path(command[0])):
        env.pop("LD_LIBRARY_PATH", None)
        env.pop("LD_PRELOAD", None)
    if not env.get("ECOS_TOOL_RESULT_DIR_FD"):
        env.pop("ECOS_ATTEMPT_ID", None)
        env.pop("ECOS_TOOL_RESULT_PATH", None)
        env.pop("ECOS_CRASH_PIPE_FD", None)
    return command, env


def parse_placeopt_version(output: str) -> PlaceOptVersion | None:
    """Parse the first line of ``ecc-placeopt --version`` output."""
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _VERSION_RE.match(line)
        if not match:
            return None
        commit = (match.group("commit") or "").strip()
        rest = match.group("rest") or ""
        cuda_match = re.search(r"CUDA=([A-Za-z0-9_+-]+)", rest)
        cuda = cuda_match.group(1) if cuda_match else ""
        return PlaceOptVersion(
            raw=line,
            version=match.group("version"),
            commit=commit,
            cuda=cuda,
        )
    return None


def query_placeopt_version(
    command: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> PlaceOptVersion | None:
    """Execute ``ecc-placeopt --version`` and return parsed metadata, or ``None``."""
    if command is None:
        command, resolved_env = get_placeopt_runtime()
        if env is None:
            env = resolved_env
    if not command:
        return None
    try:
        result = subprocess.run(
            [*command, "--version"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=_VERSION_QUERY_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return parse_placeopt_version(result.stdout.decode("utf-8", errors="replace"))


def get_placeopt_not_found_error() -> str:
    """Actionable error message when ``ecc-placeopt`` cannot be resolved."""
    explicit = os.environ.get(ECC_PLACEOPT_BINARY_ENV, "").strip()
    root = os.environ.get(ECC_PLACEOPT_ROOT_ENV, "").strip()
    checked: list[str] = []
    if explicit:
        checked.append(f"{ECC_PLACEOPT_BINARY_ENV}='{explicit}'")
    if root:
        checked.append(f"{ECC_PLACEOPT_ROOT_ENV}='{root}'")
    checked.append("PATH")
    return (
        "ecc-placeopt executable not found (checked "
        + ", ".join(checked)
        + "). Install ecc-placeopt >= 0.1.0 on PATH or set "
        f"{ECC_PLACEOPT_BINARY_ENV} / {ECC_PLACEOPT_ROOT_ENV}."
    )


def is_eda_exist() -> bool:
    """Return ``True`` when the ``ecc-placeopt`` executable is available."""
    return bool(get_placeopt_command())
