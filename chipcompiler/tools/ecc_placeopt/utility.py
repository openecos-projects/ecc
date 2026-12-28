"""Discovery and isolation of the external PlaceOpt runtime."""

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

_BINARY = "ecc-placeopt"


def _bundle(env: Mapping[str, str]) -> Path | None:
    value = getattr(sys, "_MEIPASS", None) or env.get("_MEIPASS")
    return Path(value).resolve() if value else None


def _candidates(bundle: Path | None) -> Iterator[Path]:
    if direct := os.getenv("ECC_PLACEOPT_BINARY"):
        yield Path(direct)
    if root := os.getenv("CHIPCOMPILER_ECC_PLACEOPT_ROOT"):
        yield Path(root) / "bin" / _BINARY
    for name in ("CHIPCOMPILER_RUNTIME_ROOT", "ECOS_RUNTIME_ROOT"):
        if root := os.getenv(name):
            yield Path(root) / _BINARY / "bin" / _BINARY
    executable = Path(sys.executable).resolve()
    if not bundle or not executable.is_relative_to(bundle):
        yield executable.parent.parent / _BINARY / "bin" / _BINARY
    search = os.environ.get("PATH", os.defpath)
    if bundle:
        search = os.pathsep.join(
            p
            for p in search.split(os.pathsep)
            if p and not Path(p).resolve().is_relative_to(bundle)
        )
    if found := shutil.which(_BINARY, path=search):
        yield Path(found)


def find_placeopt_binary() -> Path | None:
    bundle = _bundle(os.environ)
    for candidate in _candidates(bundle):
        path = candidate.expanduser().resolve()
        if bundle and path.is_relative_to(bundle):
            continue
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def find_placeopt_root() -> Path | None:
    binary = find_placeopt_binary()
    return binary.parent.parent if binary else None


def get_placeopt_command() -> list[str]:
    binary = find_placeopt_binary()
    return [str(binary)] if binary else []


def is_eda_exist() -> bool:
    return find_placeopt_binary() is not None


def sanitized_subprocess_env(
    base_env: Mapping[str, str] | None = None, extra_env: Mapping[str, str] | None = None
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    if "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
    env.update(extra_env or {})
    for key in ("ECOS_TOOL_RESULT_PATH", "ECOS_TOOL_RESULT_DIR_FD", "ECOS_TOOL_RESULT_FILENAME"):
        env.pop(key, None)
    bundle = _bundle(env)
    if bundle:
        for key in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "PYTHONPATH", "PYTHONHOME"):
            paths = env.pop(key, "").split(os.pathsep)
            clean = [p for p in paths if p and not Path(p).resolve().is_relative_to(bundle)]
            if clean:
                env[key] = os.pathsep.join(clean)
    return env


@dataclass(frozen=True)
class PlaceOptCapabilities:
    version: str = "unknown"
    sta_backends: tuple[str, ...] = ("ista_inc",)
    opensta_linked: bool = False
    cuda_enabled: bool = False
    supports_clock_policy: bool = False
    supports_progress_jsonl: bool = False
    profile: str = ""
    ecc_tools_commit: str = ""
    ecc_tools_placeopt_api_version: int = 0


def _version_line(binary: Path) -> str:
    try:
        probe = subprocess.run(
            [str(binary), "--version"],
            env=sanitized_subprocess_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            text=True,
            errors="replace",
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return probe.stdout.strip()


def probe_capabilities(binary: Path | str | None = None) -> PlaceOptCapabilities:
    path = Path(binary).resolve() if binary else find_placeopt_binary()
    if path is None:
        return PlaceOptCapabilities()
    manifest = path.parent.parent / "share" / _BINARY / "build-manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    line = "" if data.get("version") else _version_line(path)
    match = re.search(r"(?:ecc-placeopt\s+)?(\d+\.\d+[^\s]*)", line)
    backends = tuple(data.get("timing_backend_capabilities") or data.get("sta_backends") or ())
    linked = data.get("opensta_linked", "opensta" in backends)
    api_version = int(data.get("ecc_tools_placeopt_api_version") or 0)
    return PlaceOptCapabilities(
        version=data.get("version") or (match[1] if match else "unknown"),
        sta_backends=backends or (("ista_inc", "opensta") if linked else ("ista_inc",)),
        opensta_linked=linked,
        cuda_enabled=data.get("cuda_enabled", "CUDA=on" in line),
        supports_clock_policy=data.get("supports_clock_policy", api_version >= 2),
        supports_progress_jsonl=data.get("supports_progress_jsonl", api_version >= 2),
        profile=data.get("profile", ""),
        ecc_tools_commit=data.get("ecc_tools_commit", ""),
        ecc_tools_placeopt_api_version=api_version,
    )


def query_version(binary: Path | str | None = None) -> str:
    return probe_capabilities(binary).version
