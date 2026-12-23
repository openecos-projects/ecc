"""Run the shared synthesis script without a flow, ledger or post-synthesis steps."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.data.workspace.layout import YosysStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner, record_invocation
from chipcompiler.tools.yosys import builder, utility
from chipcompiler.tools.yosys.invocation import yosys_invocation
from chipcompiler.utility.path import require_path

from .library import Library
from .memory import Limits, inventory

PROFILE = "fast-estimate-v1"
STRATEGY = "BALANCE 0"
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@dataclass
class Mapping:
    top: str
    status: str = "failed"
    memories: list[dict] = field(default_factory=list)
    unresolved: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    ports: dict = field(default_factory=dict)
    modules: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    delay_ps: float | None = None
    version: str | None = None


def _diagnose(result: Mapping, log: str, code: int, last: str) -> None:
    """Some missing masters fail elaboration before a netlist can be written."""
    result.status = "resource_limit" if code in (-9, 137) else "failed"
    if not result.top:
        top = re.search(
            r"Automatically selected (\S+) as design top module|Top level design units:\s+(\S+)",
            log,
        )
        if top:
            result.top = top[1] or top[2]
    generated = set(re.findall(r"Generate module for cell type \\(.+):", log))
    # Slang reports the missing master in a lowercase error before Yosys's ERROR summary.
    errors = [line for line in log.splitlines() if "error:" in line.lower()]
    for line in errors:
        slang = re.search(r"unknown module '([^']+)'", line)
        native = re.search(r"Module .([^']+)' referenced in module", line)
        if slang:
            master = slang[1]
        elif native and native[1] in generated:
            master = native[1]
        else:
            continue
        result.unresolved.append({"master": master, "category": "unknown_cell", "count": 1})
        result.status = "unresolved_blackbox"
    result.warnings.append(errors[0] if errors else last or f"Yosys exited with code {code}")


def _admit(work: Path, result: Mapping, library: Library, limits: Limits) -> bool:
    modules = json.loads((work / "coarse.json").read_bytes())["modules"]
    result.top = next(n for n, m in modules.items() if int(m["attributes"].get("top", "0"), 2))
    result.ports = modules[result.top]["ports"]
    result.memories, result.warnings, stop = inventory(modules, result.top, library, limits)
    if stop:
        result.status = "unmapped_memory"
    return not stop


def synthesize(
    workspace: Workspace, library: Library, limits: Limits, *, timing: bool = False
) -> tuple[Mapping, YosysStep]:
    work = workspace.directory
    result = Mapping(workspace.design.top_module)
    command, env = utility.get_yosys_runtime()
    if not command:
        raise ValueError(utility.get_yosys_not_found_error())
    step = builder.build_step(
        workspace,
        "synthesis",
        None,
        workspace.design.origin_verilog,
        output_verilog=work / "mapped.v" if timing else None,
        step_directory=work,
    )
    builder.build_step_space(step)
    work = builder.stage_scripts(step)
    config = builder.generate_global_var_tcl(workspace, step, area_estimate=True)
    if timing:
        config += "\nset timing_estimate 1\n"
    (work / "global_var.tcl").write_text(config)
    env.pop("ECC_REPLAY_CAPTURE_DIR", None)
    args = [*command, "-T", "-q", "-l", "yosys.log", "-c", "yosys_synthesis.tcl"]
    last = ""

    def reply(line: str) -> str | None:
        nonlocal last
        if line.strip() == "ECC_COARSE_READY":
            return "map\n" if _admit(work, result, library, limits) else "stop\n"
        if line.strip():
            last = line.strip()
        return None

    with utility.yosys_temp_env(env) as runtime:
        spec = yosys_invocation(args, work, runtime, "yosys_estimate")
        runner = ProcessManagedToolRunner(merge_stderr=True, reply=reply)
        code = record_invocation(spec, runner.invoke(spec))
    with (work / "yosys.log").open(errors="replace") as log:
        # The banner gives provenance without a second Yosys invocation (-V).
        for line in log:
            if line.lstrip().startswith("Yosys "):
                result.version = utility.extract_yosys_version_token(line)
                break
        if code:
            log.seek(0)
            _diagnose(result, log.read(), code, last)
            return result, step
        if result.status == "unmapped_memory":
            return result, step
        for line in log:
            match = re.search(r"ABC: .*Delay\s*=\s*([\d.]+)\s*ps", line)
            if match:
                result.delay_ps = max(result.delay_ps or 0, float(match[1]))
    result.modules = json.loads((work / "mapped.json").read_bytes())["modules"]
    result.stats = json.loads(require_path(step.feature.stat, "synthesis statistics").read_bytes())
    result.status = "complete"
    return result, step
