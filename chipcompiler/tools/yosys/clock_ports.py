"""Check the primary clock targets against the ports of the synthesized top module.

Every step after synthesis reads the mapped netlist, so a clock port missing
from its top module is missing for all of them. Checking it here stops the flow
at synthesis instead of in the first tool that needs the clock.
"""

import difflib
import re
import zlib
from pathlib import Path

from chipcompiler.data import Workspace
from chipcompiler.data.workspace.sdc import is_generated_sdc
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.utility.gzip import open_text_maybe_gzip, read_text_maybe_gzip


def output_netlist_error(workspace: Workspace, netlist: str | Path) -> str | None:
    """Return an error if *netlist* is empty, unreadable, or lacks the top module.

    Streams line-by-line so multi-gigabyte netlists do not need to be loaded
    into memory just to verify that Yosys emitted a usable top module.
    """
    top = workspace.design.top_module or workspace.design.name
    pattern = (
        re.compile(rf"^\s*module\s+\\?{re.escape(top)}(?:\s*[#(;]|\s*$)")
        if top
        else re.compile(r"^\s*module\s+\S+")
    )
    saw_content = False
    try:
        with open_text_maybe_gzip(netlist, errors="replace") as stream:
            for line in stream:
                if line.strip():
                    saw_content = True
                if pattern.match(line):
                    return None
    except (OSError, EOFError, zlib.error) as exc:
        return f"output netlist {netlist} could not be read: {exc}"
    if not saw_content:
        return f"output netlist {netlist} is empty"
    if top:
        return f"output netlist {netlist} does not define top module {top!r}"
    return f"output netlist {netlist} does not define any module"


def missing_clock_ports(workspace: Workspace, netlist: str | Path) -> list[str]:
    """Describe each primary clock port target that the top module of *netlist* lacks.

    A complete user SDC is left to its author, and pin targets are not checked:
    a ``get_pins`` clock, or a legacy ``clock_list`` row naming a hierarchical pin.
    """
    if workspace.pdk.sdc is not None and not is_generated_sdc(workspace.pdk.sdc):
        return []
    parameters = workspace.parameters.data
    targets = [
        clock.target
        for clock in SdcInputs.from_parameters(parameters).clocks(parameters, "TYP")
        if clock.source_kind == "port" or (clock.source_kind == "auto" and "/" not in clock.target)
    ]
    if not targets:
        return []
    top = workspace.design.top_module or workspace.design.name
    ports = _module_ports(read_text_maybe_gzip(netlist), top)
    if ports is None:
        return []
    problems = []
    for target in targets:
        if target in ports:
            continue
        closest = difflib.get_close_matches(target, sorted(ports), n=3)
        hint = f"; closest ports: {', '.join(closest)}" if closest else ""
        problems.append(
            f"clock target {target!r} of the timing constraints is not a port of "
            f"top module {top!r}{hint}"
        )
    return problems


def _module_ports(netlist: str, module: str) -> set[str] | None:
    """Port names in the header of *module* as Yosys writes it; None when absent."""
    header = re.search(
        rf"^module\s+\\?{re.escape(module)}\s*\(([^)]*)\)\s*;", netlist, re.MULTILINE
    )
    if header is None:
        return None
    return {port.strip().lstrip("\\").strip() for port in header[1].split(",") if port.strip()}
