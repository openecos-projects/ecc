"""Physical and logical master metadata for the selected mapping libraries."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.pdk import PDK
from chipcompiler.data.pdk.builtins import inspection_lefs
from chipcompiler.data.workspace.tool_configs import override_paths, tool_config
from chipcompiler.tools.yosys.builder import synthesis_libraries

CONFIGS = Path(__file__).resolve().parents[2] / "ecc/configs"


@dataclass(frozen=True)
class Master:
    kind: str
    width: float = 0
    height: float = 0
    area: float | None = None
    clock_pin: str = ""

    @property
    def footprint(self) -> float:
        return self.width * self.height


@dataclass(frozen=True)
class Library:
    masters: dict[str, Master]
    nand: str
    nand_area: float
    pdk_digest: str
    library_digest: str

    def reference(self):
        return {"nand2ReferenceMaster": self.nand, "nand2ReferenceAreaUm2": self.nand_area}

    def digests(self):
        return {"pdkDigest": self.pdk_digest, "libraryDigest": self.library_digest}


def _lef(text: str, masters: dict[str, Master]) -> None:
    for match in re.finditer(
        r"(?m)^(MACRO|SITE)\s+(\S+)(.*?)\bSIZE\s+([\d.]+)\s+BY\s+([\d.]+)", text, re.S
    ):
        group, name, header, width, height = match.groups()
        klass = re.search(r"\bCLASS\s+([^;]+)", header)
        label = klass[1].strip().upper() if klass else ""
        if group == "SITE":
            kind = "site"
        elif label.startswith("BLOCK"):
            kind = "macro"
        elif label.startswith("PAD") or "CORNER" in name:
            kind = "io_pad"
        elif label.startswith(("CORE SPACER", "CORE WELLTAP", "ENDCAP")) or name.startswith(
            ("TAP", "FILL", "GFILL", "ANTENNA")
        ):
            kind = "physical_only"
        else:
            kind = "unknown_cell"
        masters[name] = Master(kind, float(width), float(height))


def _logic_kind(name: str, body: bytes, pdk: PDK) -> str:
    if b"clock_gating_integrated_cell" in body or name.startswith(("ICG", "CKGT")):
        return "clock_gate"
    if b"clocked_on" in body or re.search(rb"ff\s*\(", body) or "DFF" in name:
        return "ff"
    if b"latch" in body or name in pdk.latch_cells.values():
        return "latch"
    if name in (pdk.tie_low_cell, pdk.tie_high_cell) or name.startswith(("TIEHI", "TIELO")):
        return "tie"
    if name.startswith(("BUF", "INV", "CLKBUF", "CLKINV", "TBUF", "GBUF", "GINV")):
        return "buf_inv"
    return "comb"


def _liberty(data: bytes, masters: dict[str, Master], pdk: PDK) -> None:
    # Skip timing tables. Only cell-level attributes and clock pins are needed.
    cells = list(re.finditer(rb'cell\s*\(\s*"?([\w.$/-]+)"?\s*\)\s*\{', data))
    for i, cell in enumerate(cells):
        name = cell[1].decode()
        end = cells[i + 1].start() if i + 1 < len(cells) else len(data)
        body = data[cell.end() : end]
        area = re.search(rb"\barea\s*:\s*([\d.eE+-]+)", body)
        physical = masters.get(name, Master("unknown_cell"))
        kind = physical.kind
        if kind == "unknown_cell" and area and physical.footprint:
            kind = _logic_kind(name, body, pdk)
        clock = re.search(rb'clocked_on\s*:\s*"?[!~(]*([\w]+)', body) if kind == "ff" else None
        if kind == "clock_gate":
            clock = re.search(
                rb'pin\s*\(\s*"?(\w+)"?\s*\)\s*\{[^}]*clock_gate_clock_pin\s*:\s*true', body
            )
        masters[name] = Master(
            kind,
            physical.width,
            physical.height,
            float(area[1]) if area else None,
            clock[1].decode() if clock else "",
        )


def read_library(pdk: PDK) -> Library:
    masters: dict[str, Master] = {}
    logical = hashlib.sha256()
    physical = hashlib.sha256(pdk.config_variant.encode())
    if pdk.tech:
        physical.update(pdk.tech.read_bytes())
    for path in inspection_lefs(pdk):
        data = path.read_bytes()
        physical.update(data)
        _lef(data.decode(), masters)
    for path in synthesis_libraries(pdk.libs):
        data = Path(path).read_bytes()
        logical.update(data)
        _liberty(data, masters, pdk)
        del data
    physical.update(logical.digest())
    candidates = [
        name
        for name, m in masters.items()
        if m.area and re.search(r"(?i)(?:^|_)NAND2(?:X1(?:_|$)|_1$)", name)
    ]
    if not candidates:
        raise ValueError("No unit-drive NAND2 in the active mapping libraries")
    nand = min(candidates, key=lambda n: ("SVT" not in n, n))
    area = masters[nand].area
    assert area is not None
    return Library(masters, nand, area, physical.hexdigest(), logical.hexdigest())


def _io_definition(chip: dict, pdk: PDK) -> dict:
    io_cell = chip["io_placer"]["io_cell"]
    io_file = io_cell["definition_file_path"]
    if not io_file:
        definition = io_cell.get("definition")
        return definition if isinstance(definition, dict) else {}
    path = Path(io_file)
    candidates = (
        [path] if path.is_absolute() else reversed(override_paths(CONFIGS, io_file, pdk, "io_cell"))
    )
    return next((json.loads(p.read_text()) for p in candidates if p.is_file()), {})


def inspect_geometry(pdk: PDK) -> dict:
    library = read_library(pdk)
    cells = library.masters
    floor = tool_config(CONFIGS, "floorplan_ecc.json", pdk)
    chip = tool_config(CONFIGS, "floorplan_ecc.json", pdk, mode="io_cell")
    route = tool_config(CONFIGS, "routing_ecc.json", pdk)["RT"]
    io = _io_definition(chip, pdk)
    phy = floor["phy_placer"]
    macro = floor["macro_placer"]
    site = cells[pdk.site_core]
    layers = re.findall(
        r"\bLAYER\s+(\S+)\s+TYPE\s+ROUTING", pdk.tech.read_text() if pdk.tech else ""
    )
    first = layers.index(route["-bottom_routing_layer"])
    last = layers.index(route["-top_routing_layer"])
    corner = cells.get(io.get("corner", {}).get("master", ""))
    pad = next((cells[n] for n in io.get("signal_masters", []) if n in cells), None)
    return {
        "siteWidthUm": site.width,
        "siteHeightUm": site.height,
        "tapDistanceUm": phy["well_tap"]["distance_micron"],
        "tapCellWidthUm": cells[phy["well_tap"]["cell_name"]].width,
        "sideEndcapWidthUm": cells[phy["side_endcap"]["left_cell_name"]].width,
        "boundaryCapHeightUm": cells[phy["boundary_tap"]["top_cell_name_list"][0]].height,
        "macroPlacementHaloUm": macro["macro_placement_halo"],
        "macroRoutingHaloUm": macro["macro_routing_halo"],
        "macroDieMarginUm": floor["die_builder"]["margin"]["left_micron"],
        "ioDieMarginUm": chip["die_builder"]["margin"]["left_micron"],
        "cornerWidthUm": corner.width if corner else None,
        "signalPadWidthUm": pad.width if pad else None,
        "routingLayers": layers[first : last + 1],
        **library.reference(),
        **library.digests(),
    }
