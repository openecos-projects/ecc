"""DEF + PDK CDL SPICE netlist generator for transistor-level KLayout GDS LVS.

Reads ``.SUBCKT`` definitions from PDK CDL libraries and placed instances,
signal nets, pins, and special nets from a post-route/harden DEF file to emit
a deterministic SPICE schematic with double-quoted ``.INCLUDE`` paths.
"""

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.floorplan_pdn import resolve_io_cell_definition_path
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.paths import workspace_config_key_path
from chipcompiler.tools.klayout_tool.bondpads import SCHEME_CELLS
from chipcompiler.tools.klayout_tool.def_text import (
    extract_def_section,
    read_def_text,
    split_def_statements,
    unescape_def_name,
)
from chipcompiler.utility.gzip import read_text_maybe_gzip

_PHYSICAL_ONLY_RE = re.compile(
    r"^(?:PCORNER|PFILL\w*|FILL[0-9]+\w*|TAP\w*|ENDCAP\w*|ics55_sealring)$",
    re.IGNORECASE,
)
_KNOWN_BONDPAD_MASTERS: frozenset[str] = frozenset(
    name for kind_map in SCHEME_CELLS.values() for names in kind_map.values() for name in names
) | frozenset({"PAD_P50", "PAD_P55"})

_DEFAULT_GLOBAL_CONNECT: dict[str, str] = {
    "VDD": "VDD",
    "VNW": "VDD",
    "VSS": "VSS",
    "VPW": "VSS",
    "VDDD": "VDDIO",
    "VSSD": "VSSIO",
    "POC": "POC",
}


@dataclass(frozen=True)
class CdlSubckt:
    """Parsed ``.SUBCKT`` header and device presence flag from a CDL file."""

    name: str
    ports: tuple[str, ...]
    source_path: Path
    has_devices: bool


@dataclass(frozen=True)
class DefComponent:
    """One placed component from the DEF ``COMPONENTS`` section."""

    instance: str
    master: str


@dataclass(frozen=True)
class DefNetlistData:
    """Connectivity extracted from a DEF file for SPICE netlist generation."""

    design: str
    pins: list[str]
    components: list[DefComponent]
    pin_connections: dict[str, dict[str, str]]
    special_nets: dict[str, str]
    special_net_pins: dict[str, dict[str, str]]
    wildcard_special_pins: dict[str, str]


@dataclass(frozen=True)
class SpiceNetlistResult:
    """Summary of a generated LVS schematic SPICE netlist."""

    spice_path: Path
    included_cdls: list[Path]
    emitted_instances: int
    omitted_physical_instances: int
    top_ports: list[str]
    #: Library cells (CDL subcircuits with devices) the schematic instantiates, sorted.
    library_cells: list[str]


def _spice_instance_name(inst: str) -> str:
    """Return a SPICE ``X...`` instance identifier without whitespace."""
    cleaned = re.sub(r"\s+", "_", inst)
    return cleaned if cleaned.upper().startswith("X") else f"X{cleaned}"


def _join_spice_lines(text: str) -> list[str]:
    """Merge SPICE ``+`` continuation lines while stripping comments and blanks."""
    logical: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("*"):
            continue
        if stripped.startswith("+") and logical:
            logical[-1] = f"{logical[-1]} {stripped[1:].strip()}"
        else:
            logical.append(stripped)
    return logical


def parse_cdl_subckts(cdl_paths: Sequence[Path | str]) -> dict[str, CdlSubckt]:
    """Parse ``.SUBCKT`` headers and device presence across one or more CDL files."""
    subckts: dict[str, CdlSubckt] = {}
    for raw_path in cdl_paths:
        path = Path(raw_path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"PDK CDL file not found: {path}")
        lines = _join_spice_lines(read_text_maybe_gzip(path, errors="replace"))
        current_name: str | None = None
        current_ports: tuple[str, ...] = ()
        has_devices = False
        for line in lines:
            code = line.split("$", 1)[0].strip()
            if not code:
                continue
            tokens = code.split()
            head = tokens[0].upper()
            if head == ".SUBCKT" and len(tokens) >= 2:
                current_name = tokens[1]
                ports = [t for t in tokens[2:] if "=" not in t and t != "/"]
                current_ports = tuple(ports)
                has_devices = False
            elif head == ".ENDS":
                if current_name is not None and current_name not in subckts:
                    subckts[current_name] = CdlSubckt(
                        name=current_name,
                        ports=current_ports,
                        source_path=path,
                        has_devices=has_devices,
                    )
                current_name = None
                current_ports = ()
                has_devices = False
            elif current_name is not None and not head.startswith("."):
                has_devices = True
    return subckts


def parse_def_for_lvs(def_path: Path | str) -> DefNetlistData:
    """Parse ``DESIGN``, ``PINS``, ``COMPONENTS``, ``NETS``, and ``SPECIALNETS`` from DEF."""
    path = Path(def_path)
    if not path.is_file():
        raise FileNotFoundError(f"DEF file not found: {path}")
    text = read_def_text(path)

    design_match = re.search(r"^\s*DESIGN\s+(\S+)\s*;", text, re.MULTILINE)
    design = unescape_def_name(design_match.group(1)) if design_match else ""

    pins: list[str] = []
    for stmt in split_def_statements(extract_def_section(text, "PINS")):
        net_match = re.search(r"\+\s*NET\s+(\S+)", stmt)
        if net_match:
            pin_name = unescape_def_name(net_match.group(1))
        else:
            parts = stmt.split()
            pin_name = unescape_def_name(parts[1]) if len(parts) > 1 else ""
        if pin_name and pin_name not in pins:
            pins.append(pin_name)

    components: list[DefComponent] = []
    for stmt in split_def_statements(extract_def_section(text, "COMPONENTS")):
        parts = stmt.split()
        if len(parts) >= 3:
            components.append(
                DefComponent(
                    instance=unescape_def_name(parts[1]),
                    master=unescape_def_name(parts[2]),
                )
            )

    pin_connections: dict[str, dict[str, str]] = {}
    conn_re = re.compile(r"\(\s*(\S+)\s+(\S+)\s*\)")
    for stmt in split_def_statements(extract_def_section(text, "NETS")):
        header = stmt.split("+", 1)[0]
        parts = header.split()
        if len(parts) < 2:
            continue
        net_name = unescape_def_name(parts[1])
        for raw_inst, raw_pin in conn_re.findall(header):
            inst = unescape_def_name(raw_inst)
            pin = unescape_def_name(raw_pin)
            if inst == "PIN":
                if net_name not in pins:
                    pins.append(net_name)
                continue
            pin_connections.setdefault(inst, {})[pin] = net_name

    special_nets: dict[str, str] = {}
    special_net_pins: dict[str, dict[str, str]] = {}
    wildcard_special_pins: dict[str, str] = {}
    for stmt in split_def_statements(extract_def_section(text, "SPECIALNETS")):
        header = stmt.split("+", 1)[0]
        parts = header.split()
        if len(parts) < 2:
            continue
        net_name = unescape_def_name(parts[1])
        use_match = re.search(r"\+\s*USE\s+(\S+)", stmt)
        special_nets[net_name] = use_match.group(1).upper() if use_match else ""
        for raw_inst, raw_pin in conn_re.findall(header):
            inst = unescape_def_name(raw_inst)
            pin = unescape_def_name(raw_pin)
            if inst == "*":
                wildcard_special_pins[pin] = net_name
            elif inst != "PIN":
                special_net_pins.setdefault(inst, {})[pin] = net_name

    return DefNetlistData(
        design=design,
        pins=pins,
        components=components,
        pin_connections=pin_connections,
        special_nets=special_nets,
        special_net_pins=special_net_pins,
        wildcard_special_pins=wildcard_special_pins,
    )


def load_global_connect(workspace: Workspace) -> dict[str, str]:
    """Load ``instance_pin_name -> net_name`` global PG connections for *workspace*."""
    mapping = dict(_DEFAULT_GLOBAL_CONNECT)
    if workspace.directory:
        fp_path = workspace_config_key_path(workspace.directory, StepEnum.FLOORPLAN.value)
        if fp_path is not None and fp_path.is_file():
            try:
                payload = json.loads(fp_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"unreadable floorplan config {fp_path}: {exc}") from exc
            entries = (payload.get("pdn_generator") or {}).get("global_connect") or []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                pin = str(entry.get("instance_pin_name") or "").strip()
                net = str(entry.get("net_name") or "").strip()
                if pin and net:
                    mapping[pin] = net
    return mapping


def _resolve_port_net(
    inst: str,
    port: str,
    def_data: DefNetlistData,
    global_connect: Mapping[str, str],
) -> tuple[str, bool]:
    """Return ``(net_name, is_global_pg)`` for one cell instance port."""
    if port in def_data.pin_connections.get(inst, {}):
        return def_data.pin_connections[inst][port], False
    if port in def_data.special_net_pins.get(inst, {}):
        return def_data.special_net_pins[inst][port], True
    if port in def_data.wildcard_special_pins:
        return def_data.wildcard_special_pins[port], True
    if port in def_data.special_nets:
        return port, True
    if port in global_connect:
        return global_connect[port], True
    safe_inst = re.sub(r"[^A-Za-z0-9_]", "_", inst)
    return f"__unconn_{safe_inst}_{port}", False


def load_bondpad_masters(workspace: Workspace) -> set[str]:
    """Load configured pinless bondpad overlay master names from the workspace IO definition."""
    def_path = resolve_io_cell_definition_path(workspace)
    if def_path is None or not def_path.is_file():
        return set()
    try:
        payload = json.loads(def_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"unreadable IO cell definition {def_path}: {exc}") from exc
    bond_pads = payload.get("bond_pads") if isinstance(payload, dict) else None
    masters = bond_pads.get("masters") if isinstance(bond_pads, dict) else None
    if not isinstance(masters, dict):
        return set()
    return {str(name) for name in masters if isinstance(name, str) and name}


def generate_spice_netlist(
    def_path: Path | str,
    cdl_paths: Sequence[Path | str],
    output_spice: Path | str,
    *,
    top_cell: str | None = None,
    global_connect: Mapping[str, str] | None = None,
    extra_physical_masters: Collection[str] | None = None,
) -> SpiceNetlistResult:
    """Generate a quoted-``.INCLUDE`` SPICE schematic from DEF and PDK CDL libraries."""
    if not cdl_paths:
        raise ValueError("At least one PDK CDL file is required to generate LVS SPICE netlist")

    subckts = parse_cdl_subckts(cdl_paths)
    def_data = parse_def_for_lvs(def_path)
    design_name = top_cell or def_data.design
    if not design_name:
        raise ValueError(f"Unable to determine top cell name from DEF: {def_path}")

    gc_map = dict(_DEFAULT_GLOBAL_CONNECT)
    if global_connect is not None:
        gc_map.update(global_connect)

    top_ports: list[str] = list(def_data.pins)
    for special_net in def_data.special_nets:
        if special_net not in top_ports:
            top_ports.append(special_net)

    used_cdls: list[Path] = []
    instance_lines: list[str] = []
    omitted_physical = 0
    library_cells: set[str] = set()
    allowed_bondpads = _KNOWN_BONDPAD_MASTERS | set(extra_physical_masters or ())

    for comp in def_data.components:
        subckt = subckts.get(comp.master)
        if subckt is None:
            is_physical = bool(_PHYSICAL_ONLY_RE.match(comp.master)) or (
                comp.master in allowed_bondpads
            )
            if is_physical:
                if def_data.pin_connections.get(comp.instance):
                    raise ValueError(
                        f"Physical-only cell {comp.master!r} (instance {comp.instance!r}) "
                        "has electrical signal connections in DEF"
                    )
                omitted_physical += 1
                continue
            raise ValueError(
                f"Active cell {comp.master!r} (instance {comp.instance!r}) "
                f"is missing from PDK CDL netlists"
            )
        if not subckt.has_devices:
            omitted_physical += 1
            continue

        if subckt.source_path not in used_cdls:
            used_cdls.append(subckt.source_path)

        bound_nets: list[str] = []
        for port in subckt.ports:
            net_name, is_pg = _resolve_port_net(comp.instance, port, def_data, gc_map)
            bound_nets.append(net_name)
            if is_pg and net_name not in top_ports:
                top_ports.append(net_name)

        inst_token = _spice_instance_name(comp.instance)
        instance_lines.append(f"{inst_token} {' '.join(bound_nets)} {subckt.name}")
        library_cells.add(subckt.name)

    if not used_cdls:
        used_cdls = [Path(p).resolve() for p in cdl_paths]

    lines: list[str] = [
        f"* Generated by ECC KLayout LVS netlister for {design_name}",
        *(f'.INCLUDE "{cdl_path}"' for cdl_path in used_cdls),
        "",
        f".SUBCKT {design_name} {' '.join(top_ports)}".rstrip(),
        *instance_lines,
        f".ENDS {design_name}",
        "",
    ]

    spice_path = Path(output_spice)
    spice_path.parent.mkdir(parents=True, exist_ok=True)
    spice_path.write_text("\n".join(lines), encoding="utf-8")

    return SpiceNetlistResult(
        spice_path=spice_path,
        included_cdls=used_cdls,
        emitted_instances=len(instance_lines),
        omitted_physical_instances=omitted_physical,
        top_ports=top_ports,
        library_cells=sorted(library_cells),
    )
