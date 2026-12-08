"""Discover RTL interfaces and configure a local project through the public CLI."""

import re
import sys
import tomllib
from pathlib import Path

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import OutputBudgeter, PathGuard, json_text

from .local_files import read_text, walk_files
from .local_project import LocalProject
from .mpc import matches_mpc_ports
from .runner import EccSubprocessRunner
from .source_text import RTL_SUFFIXES, source_path

_ID = r"[a-zA-Z_][\w$]*"
_MODULE = re.compile(rf"\bmodule\s+(?:automatic\s+)?({_ID})\s*(.*?);(.*?)\bendmodule\b", re.S)
_CLOCK = re.compile(r"(?:^|_)(?:clk|clock|aclk|pclk|hclk)(?:$|_)", re.I)
_RESET = re.compile(r"(?:^|_)(?:a?resetn?|a?rstn?)(?:$|_)", re.I)
_FIELDS = {
    "topModule": "design.top",
    "frequencyMhz": "design.frequency_mhz",
    "clockPort": "design.clock_port",
    "noClock": "flow.no_clock",
    "flowPreset": "flow.preset",
}


def _rtl_files(guard: PathGuard, names: list[str] | None) -> list[Path]:
    if names is None:
        paths = (
            p
            for p in walk_files(guard, guard.resolve_unlinked("rtl"))
            if p.suffix.lower() in RTL_SUFFIXES
        )
    else:
        paths = (guard.resolve_unlinked(source_path(name)) for name in names)
    files = []
    for path in paths:
        if len(files) == 64:
            raise ToolError("Select up to 64 sources using rtlFiles")
        if path.suffix.lower() not in RTL_SUFFIXES or not path.is_file():
            raise ToolError("Expected an existing Verilog or SystemVerilog source")
        files.append(path)
    return files


def _without_parameters(text: str) -> str:
    """Remove balanced #(…) clauses before matching ports or instances."""
    parts = []
    end = 0
    for match in re.finditer(r"#\s*\(", text):
        if match.start() < end:
            continue
        parts.append(text[end : match.start()])
        depth = 1
        end = match.end()
        while depth and end < len(text):
            depth += (text[end] == "(") - (text[end] == ")")
            end += 1
    return " ".join([*parts, text[end:]])


def _input_ports(header: str, body: str) -> list[str]:
    ports = []
    direction = ""
    legacy = not re.search(r"\b(input|inout|output)\b", header)
    declarations = re.findall(r"\b((?:input|output|inout)\s+[^;]+);", body) if legacy else [header]
    for declaration in declarations:
        for item in declaration.split(","):
            if match := re.search(r"\b(input|output|inout)\b", item):
                direction = match[1]
            bare = re.sub(r"\[[^\]]*\]", "", item.partition("=")[0]).strip()
            if direction in ("input", "inout") and (port := re.search(rf"({_ID})$", bare)):
                ports.append(port[1])
    return ports


def _discover(
    files: list[Path], root: Path, current: Arguments, preferred: str | None
) -> Arguments:
    modules: dict[str, Arguments] = {}
    children: dict[str, set[str]] = {}
    sequential = set()
    for path in files:
        text = re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', " ", read_text(path), flags=re.S)
        for name, raw_header, body in _MODULE.findall(text):
            header = _without_parameters(raw_header).strip().removeprefix("(").removesuffix(")")
            ports = _input_ports(header, body)
            modules[name] = {
                "name": name,
                "clockPorts": [p for p in ports if _CLOCK.search(p)],
                "resetPorts": [p for p in ports if _RESET.search(p)],
                "mpc66Detected": not raw_header.lstrip().startswith("#")
                and matches_mpc_ports(header, body),
            }
            children[name] = set(
                re.findall(rf"\b({_ID})\s+(?={_ID}\s*\()", _without_parameters(body))
            )
            if re.search(r"\b(posedge|negedge|always_ff|always_latch)\b", body):
                sequential.add(name)
    instantiated = set().union(*children.values())
    roots = [name for name in modules if name not in instantiated]
    top = preferred if preferred in roots else next(iter(roots), None)
    for name, row in modules.items():
        row["topCandidate"] = name in roots
    selected = modules.get(top or "", {})
    clocks = selected.get("clockPorts", [])
    reachable = set()
    pending = [top] if top else []
    while pending:
        name = pending.pop()
        if name in reachable:
            continue
        reachable.add(name)
        pending.extend(children[name].intersection(modules))
    return {
        "rtlFiles": [str(path.relative_to(root)) for path in files],
        "modules": list(modules.values())[:64],
        "recommendedTopModule": top,
        "recommendedClockPorts": clocks,
        "recommendedNoClock": bool(top and not clocks and sequential.isdisjoint(reachable)),
        "mpc66Detected": selected.get("mpc66Detected", False),
        "currentConfig": current,
    }


def _default_clock(template: Path) -> tuple[str, float]:
    # A single primary clock can be expressed by scalar design settings.
    # Preserve richer timing inputs for an explicit user edit.
    values = tomllib.loads(read_text(template))
    active = {
        key: "\n".join(
            line.strip()
            for line in value.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
        for key, value in values.items()
        if isinstance(value, str)
    }
    match = re.fullmatch(
        r"create_clock -name \S+ -period ([\d.]+) \[get_ports (\w+)\]",
        active.pop("primary_clocks", ""),
    )
    if not match or any(active.values()) or float(match[1]) <= 0:
        raise ToolError("Edit the project's external design.sdc to change its timing constraints")
    return match[2], 1000 / float(match[1])


def project_configure(
    project: LocalProject, runner: EccSubprocessRunner, args: Arguments
) -> Arguments:
    guard = PathGuard(project.path)
    config = guard.resolve_unlinked("ecc.toml")
    guard.resolve_unlinked("project.json")
    doc = tomllib.loads(read_text(config)) if config.is_file() else {}
    design = doc.get("design", {})
    base = project.manifest.get("base_design", {})
    current = {
        "topModule": design.get("top", base.get("top_module")),
        "clockPort": design.get("clock_port", base.get("clock")),
        "frequencyMhz": design.get("frequency_mhz", base.get("frequency_mhz")),
        "noClock": doc.get("flow", {}).get("no_clock", False),
        "flowPreset": doc.get("flow", {}).get("preset"),
    }
    workspaces = [row["workspace_id"] for row in project.workspaces]
    if args["action"] == "discover":
        files = _rtl_files(guard, args.get("rtlFiles"))
        discovery = {
            **_discover(files, project.path, current, args.get("topModule", current["topModule"])),
            "workspaces": workspaces[:64],
        }
        if not OutputBudgeter(16384).fits_wire_budget(json_text(discovery)):
            raise ToolError("Discovery exceeds the response limit. Select fewer rtlFiles.")
        return discovery

    workspace = PathGuard.workspace_id(args.get("workspaceId", "baseline"))
    if workspace in workspaces:
        existing = guard.resolve_unlinked(project.entry(workspace)["workspace_path"])
        if existing == project.path or not existing.is_dir():
            raise ToolError("Registered workspace directory is missing or invalid")
    else:
        guard.resolve_unlinked(workspace)
    changes = {key: args[key] for key in _FIELDS if key in args}
    proposed = {**current, **changes}
    if proposed["noClock"] and "clockPort" in args:
        raise ToolError("clockPort conflicts with noClock=true")
    if "frequencyMhz" in args and not 0 < args["frequencyMhz"] <= sys.float_info.max:
        raise ToolError("frequencyMhz must be positive and finite")
    options = []
    if design.get("sdc") and changes.keys() & {"clockPort", "frequencyMhz", "noClock"}:
        clock, frequency = _default_clock(guard.resolve_unlinked(design["sdc"]))
        options.extend(("--unset", "design.sdc"))
        proposed["externalTimingInput"] = None
        changes.setdefault("frequencyMhz", frequency)
        if not proposed["noClock"]:
            changes.setdefault("clockPort", clock)
        proposed.update(changes)
    if proposed["noClock"]:
        proposed["clockPort"] = None
        if "clock_port" in design:
            options.extend(("--unset", "design.clock_port"))
    for key, value in changes.items():
        options.extend(("--set", f"{_FIELDS[key]}={value}"))
    if "rtlFiles" in args:
        files = _rtl_files(guard, args["rtlFiles"])
        names = list(dict.fromkeys(str(p.relative_to(project.path)) for p in files))
        proposed["rtlFiles"] = list(dict.fromkeys([*design.get("rtl", []), *names]))
        for name in names:
            options.extend(("--add-rtl", name))
    result = {
        "dryRun": args.get("dryRun", False),
        "proposedConfig": proposed,
        "workspaceId": workspace,
        "willCreateWorkspace": workspace not in workspaces,
        "runFlow": args.get("runFlow", False),
        "fromStep": args.get("fromStep", "synthesis"),
        "toStep": args.get("toStep", "harden"),
    }
    if result["dryRun"]:
        return result
    selector = project.cli_args()
    if options:
        runner.run("project", "apply", *selector, *options, "--plain", plain=True)
    if result["willCreateWorkspace"]:
        runner.run("workspace", "create", *selector, "--", workspace, plain=True)
    if result["runFlow"]:
        runner.run(
            "run",
            *selector,
            "--workspace",
            workspace,
            "--from",
            result["fromStep"],
            "--to",
            result["toStep"],
            "--plain",
            plain=True,
            timeout=3600,
        )
    return result
