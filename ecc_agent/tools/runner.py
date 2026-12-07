"""Run the public ECC CLI and optional host executables."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ecc_agent.mcp.registry import ToolError


def resolve_ecc_bin(override: str | None = None) -> tuple[str, ...]:
    if override:
        path = Path(override).expanduser()
        executable = shutil.which(str(path.resolve())) or shutil.which(str(path))
        if executable is None:
            raise ValueError("--ecc-bin must identify an executable")
        return (str(Path(executable).resolve()),)
    if getattr(sys, "frozen", False):
        return (sys.executable,)
    if importlib.util.find_spec("chipcompiler") is not None:
        return (sys.executable, "-m", "chipcompiler.cli.main")
    executable = shutil.which("ecc")
    if executable:
        return (executable,)
    raise ValueError("ECC CLI unavailable. Install ECC or set --ecc-bin.")


def discover_optional_tools() -> dict[str, str | None]:
    fe_home = os.environ.get("CHIPCOMPILER_ECC_FE_ROOT")
    fe_exe = shutil.which(str(Path(fe_home).expanduser() / "bin/ecc-fe")) if fe_home else None
    return {
        "ecc_fe": fe_exe or shutil.which("ecc-fe"),
        "chipgeom_probe_cli": shutil.which("chipgeom-probe-cli") or shutil.which("chipgeom-probe"),
    }


class EccSubprocessRunner:
    def __init__(self, command: Sequence[str], root: Path, *, timeout: float = 300):
        self.command = tuple(command)
        # Retain the launcher's cwd for source-tree python -m invocations.
        self.root = root
        self.timeout = timeout

    def run(
        self,
        *args: str,
        command: Sequence[str] | None = None,
        plain: bool = False,
        accepted: tuple[int, ...] = (0,),
        timeout: float | None = None,
    ) -> Any:
        argv = [*(self.command if command is None else command), *args]
        env = dict(os.environ)
        if command is not None and getattr(sys, "frozen", False):
            original = env.pop("LD_LIBRARY_PATH_ORIG", None)
            if original is None:
                env.pop("LD_LIBRARY_PATH", None)
            else:
                env["LD_LIBRARY_PATH"] = original
        try:
            completed = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                shell=False,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=self.root,
                timeout=self.timeout if timeout is None else timeout,
            )
        except subprocess.TimeoutExpired:
            raise ToolError("ECC command timed out") from None
        if completed.returncode not in accepted:
            detail = completed.stderr.strip() or completed.stdout.strip()
            raise ToolError(
                f"ECC command exited with status {completed.returncode}: {detail[:2000]}"
            )
        if plain:
            return completed.stdout
        try:
            return json.loads(completed.stdout)
        except ValueError:
            raise ToolError("ECC command returned invalid JSON") from None
