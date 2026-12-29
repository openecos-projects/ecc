"""Bounded hierarchy check using frozen workspace RTL."""

import re
import tempfile
from pathlib import Path

from chipcompiler.data.workspace.models import Workspace
from chipcompiler.diagnostics.core.findings import Checks, finding
from chipcompiler.diagnostics.core.model import ToolInvocationError
from chipcompiler.runtime.protocol.invocation import InvocationSpec
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.runtime.supervisor.observation import new_attempt_id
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
            spec = InvocationSpec(
                argv=(
                    *command,
                    "-Q",
                    "-T",
                    "-q",
                    "-f",
                    "verilog -sv",
                    "-p",
                    f"hierarchy -check -top {top}",
                    *map(str, sources),
                ),
                cwd=Path(scratch),
                step_id="synthesis",
                step_kind="synthesis",
                capability="synthesis.rtl@1",
                tool_id="yosys",
                tool_version="unknown",
                attempt_id=new_attempt_id(),
                invocation_id="hierarchy",
                env=env,
                inherit_env=False,
                timeout_sec=30,
            )
            result = ProcessManagedToolRunner().invoke(spec)
            if result.timed_out:
                skipped("Yosys hierarchy check timed out after 30 seconds.")
                return
            stderr = result.stderr_log_path.read_text(errors="replace").strip()
    except (OSError, ToolInvocationError) as exc:
        skipped(str(exc))
        return
    if result.raw_returncode != 0:
        checks.report(
            "semantics",
            finding(
                code,
                stderr.splitlines()[-1][:500] if stderr else "RTL hierarchy check failed.",
                step="synthesis",
            ),
        )
    else:
        checks.add("semantics", code, "pass", f"Elaborated {top}.", "synthesis")
