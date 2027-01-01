"""Discovery and isolation of the external PlaceOpt runtime."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from chipcompiler.diagnostics.core.model import ToolInvocationError
from chipcompiler.runtime.protocol.invocation import InvocationSpec
from chipcompiler.runtime.protocol.termination import (
    get_active_attempt_id,
    get_active_upstream_generations,
)
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.runtime.supervisor.observation import new_attempt_id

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
    env.update(extra_env or {})
    for key in (
        "LD_LIBRARY_PATH",
        "LD_LIBRARY_PATH_ORIG",
        "LD_PRELOAD",
        "DYLD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "PYTHONPATH",
        "PYTHONHOME",
        "ECOS_ATTEMPT_ID",
        "ECOS_CRASH_PIPE_FD",
        "ECOS_TOOL_RESULT_PATH",
        "ECOS_TOOL_RESULT_DIR_FD",
        "ECOS_TOOL_RESULT_FILENAME",
    ):
        env.pop(key, None)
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
    supports_post_gr_setup_temp_c: bool = False


def resolve_sta_backend(
    native: Mapping[str, Any], capabilities: PlaceOptCapabilities | None
) -> str:
    requested = native.get("sta_backend")
    if requested in (None, "", "auto"):
        # Standalone scenario construction has no runtime to constrain auto.
        if capabilities is None or (
            capabilities.opensta_linked and "opensta" in capabilities.sta_backends
        ):
            return "opensta"
        return capabilities.sta_backends[0]
    sta = str(requested)
    if capabilities and capabilities.sta_backends and sta not in capabilities.sta_backends:
        raise ValueError(
            f"PlaceOpt STA backend '{sta}' is not supported by the active "
            f"ecc-placeopt runtime (available: {', '.join(capabilities.sta_backends)})"
        )
    return sta


def _version_line(binary: Path) -> str:
    try:
        with tempfile.TemporaryDirectory(prefix="ecc-placeopt-probe-") as scratch:
            spec = InvocationSpec(
                argv=(str(binary), "--version"),
                cwd=Path(scratch),
                env=sanitized_subprocess_env(),
                inherit_env=False,
                step_id="placement",
                step_kind="placement",
                capability="placement.global@1",
                tool_id="placeopt",
                tool_version="unknown",
                attempt_id=get_active_attempt_id() or new_attempt_id(),
                upstream_generation_ids=get_active_upstream_generations(),
                invocation_id="placeopt_version_probe",
                timeout_sec=5,
                log_dir=Path(scratch),
                tool_result_path=Path(scratch) / "tool-result.v1.json",
            )
            report = ProcessManagedToolRunner(merge_stderr=False, stdin_devnull=True).invoke(spec)
            if report.timed_out or report.raw_returncode != 0:
                return ""
            return report.stdout_log_path.read_text(encoding="utf-8", errors="replace").strip()
    except (OSError, ToolInvocationError, subprocess.SubprocessError):
        return ""


def _version_at_least(version: str, minimum: tuple[int, int, int]) -> bool:
    try:
        return Version(version) >= Version(".".join(map(str, minimum)))
    except InvalidVersion:
        return False


def probe_capabilities(binary: Path | str | None = None) -> PlaceOptCapabilities:
    path = Path(binary).resolve() if binary else find_placeopt_binary()
    if path is None:
        return PlaceOptCapabilities()
    manifest = path.parent.parent / "share" / _BINARY / "build-manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    line = "" if data.get("version") else _version_line(path)
    match = re.search(r"(?:ecc-placeopt\s+)?(\d+\.\d+[^\s]*)", line)
    version = data.get("version") or (match[1] if match else "unknown")
    raw_post_gr_temp = data.get("supports_post_gr_setup_temp_c")
    backends = tuple(data.get("timing_backend_capabilities") or data.get("sta_backends") or ())
    linked = data.get("opensta_linked", "opensta" in backends)
    api_version = int(data.get("ecc_tools_placeopt_api_version") or 0)
    return PlaceOptCapabilities(
        version=version,
        sta_backends=backends or (("opensta", "ista_inc") if linked else ("ista_inc",)),
        opensta_linked=linked,
        cuda_enabled=data.get("cuda_enabled", "CUDA=on" in line),
        supports_clock_policy=data.get("supports_clock_policy", api_version >= 2),
        supports_progress_jsonl=data.get("supports_progress_jsonl", api_version >= 2),
        profile=data.get("profile", ""),
        ecc_tools_commit=data.get("ecc_tools_commit", ""),
        ecc_tools_placeopt_api_version=api_version,
        supports_post_gr_setup_temp_c=(
            raw_post_gr_temp
            if isinstance(raw_post_gr_temp, bool)
            else _version_at_least(version, (0, 2, 0))
        ),
    )


def query_version(binary: Path | str | None = None) -> str:
    return probe_capabilities(binary).version
