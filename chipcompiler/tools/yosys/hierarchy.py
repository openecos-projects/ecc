"""Bounded hierarchy check using frozen workspace RTL."""

import re
import subprocess
import tempfile

from chipcompiler.data.workspace import Workspace
from chipcompiler.diagnostics.core.findings import Checks, finding
from chipcompiler.tools.yosys.utility import get_yosys_runtime
from chipcompiler.utility.filelist import parse_filelist


def check_hierarchy(checks: Checks, ws: Workspace) -> None:
    code = "synthesis.hierarchy"

    def skipped(reason: str) -> None:
        checks.add("semantics", code, "unverified", reason, "synthesis")

    command, env = get_yosys_runtime()
    if not command:
        skipped("Yosys is unavailable.")
        return
    top = ws.design.top_module
    if not top:
        checks.report("semantics", finding(code, "Missing design.top.", step="synthesis"))
        return
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", top):
        skipped("Escaped top module names require the synthesis frontend.")
        return
    origin = ws.directory / "origin"
    filelist = ws.design.input_filelist
    if filelist:
        if any(line.lstrip().startswith(("+", "-")) for line in filelist.read_text().splitlines()):
            skipped("Filelist directives require the configured synthesis frontend.")
            return
        sources = [filelist.parent / item for item in parse_filelist(str(filelist))]
    else:
        sources = [ws.design.origin_verilog] if ws.design.origin_verilog else []
    if not sources or not all(path.resolve().is_relative_to(origin) for path in sources):
        skipped("Frozen RTL is unavailable.")
        return
    try:
        with tempfile.TemporaryDirectory(prefix="ecc-hierarchy-", dir="/tmp") as scratch:
            # Filenames are positional arguments. Only the validated identifier enters a command.
            result = subprocess.run(
                [
                    *command,
                    "-Q",
                    "-T",
                    "-q",
                    "-f",
                    "verilog -sv",
                    "-p",
                    f"hierarchy -check -top {top}",
                    *map(str, sources),
                ],
                cwd=scratch,
                env=env,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        skipped(str(exc))
        return
    if result.returncode:
        checks.report(
            "semantics",
            finding(
                code,
                result.stderr.strip().splitlines()[-1][:500]
                if result.stderr.strip()
                else "RTL hierarchy check failed.",
                step="synthesis",
            ),
        )
    else:
        checks.add("semantics", code, "pass", f"Elaborated {top}.", "synthesis")
