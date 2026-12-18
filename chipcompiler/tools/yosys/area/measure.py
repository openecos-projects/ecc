"""Disjoint physical area and connectivity from the mapped Yosys design."""

import math
from collections import Counter, defaultdict

from .library import Library, Master
from .memory import module_counts
from .runner import Mapping

STANDARD = {
    "comb": "comb",
    "ff": "ff",
    "latch": "latch",
    "clock_gate": "clockGate",
    "buf_inv": "bufferInv",
    "tie": "tie",
}
HIGH_FANOUT = 32


def ports(summary: dict) -> dict:
    bits = Counter()
    for port in summary.values():
        bits[port["direction"]] += len(port["bits"])
    return {
        "totalPortBits": bits.total(),
        "inputBits": bits["input"],
        "outputBits": bits["output"],
        "inoutBits": bits["inout"],
        "portCount": len(summary),
    }


def _leaf_counts(mapping: Mapping) -> Counter[str]:
    counts = Counter()
    if mapping.modules:
        stats = mapping.stats["modules"]
        for module, weight in module_counts(mapping.modules, mapping.top).items():
            record = stats.get("\\" + module, stats.get(module))
            if not record:
                continue  # Blackbox definitions are leaves in their parent.
            for name, count in record["num_cells_by_type"].items():
                if name not in stats and "\\" + name not in stats:
                    counts[name] += weight * count
    return counts


def _area(mapping: Mapping, library: Library, counts: Counter[str]) -> dict:
    totals: dict[str, float] = defaultdict(int)
    vt: dict[str, float] = defaultdict(float)
    macros = []
    unresolved = list(mapping.unresolved)
    lef = 0.0
    status = mapping.status
    for name, count in counts.items():
        master = library.masters.get(
            name, Master("generic_yosys" if name.startswith("$") else "unknown_cell")
        )
        kind = master.kind
        if kind in STANDARD:
            assert master.area is not None
            area = count * master.area
            lef += count * master.footprint
            totals[STANDARD[kind] + "Count"] += count
            totals[STANDARD[kind] + "AreaUm2"] += area
            threshold = next((v for v in ("svt", "lvt", "hvt") if v in name.lower()), "other")
            vt[threshold] += area
        elif kind in ("macro", "io_pad", "physical_only"):
            macros.append(
                {
                    "master": name,
                    "count": count,
                    "category": kind,
                    "widthUm": master.width,
                    "heightUm": master.height,
                    "areaUm2": master.footprint,
                    "libertyAreaUm2": master.area,
                    "source": "lef_and_liberty" if master.area is not None else "lef_only",
                }
            )
        else:
            unresolved.append({"master": name, "count": count, "category": kind})
            if kind == "generic_yosys":
                if status == "complete":
                    status = "partial"
            else:
                status = "unresolved_blackbox"
    breakdown = {
        prefix + suffix: round(totals[prefix + suffix], 8)
        for prefix in STANDARD.values()
        for suffix in ("Count", "AreaUm2")
    }
    area = round(sum(breakdown[p + "AreaUm2"] for p in STANDARD.values()), 8)
    return {
        "status": status,
        "mappedStdCellAreaUm2": area,
        "mappedStdCellCount": sum(breakdown[p + "Count"] for p in STANDARD.values()),
        "gateEquivalentNand2": area / library.nand_area,
        **library.reference(),
        "libertyLefReconciliationPct": round(abs(area - lef) * 100 / lef, 8) if lef else None,
        "breakdown": breakdown,
        "vtAreaBreakdown": {v + "Um2": round(vt[v], 8) for v in ("svt", "lvt", "hvt", "other")},
        "macroInventory": macros,
        "unresolvedInstances": unresolved,
    }


def _structure(mapping: Mapping, library: Library, area: float, clock: str) -> tuple[dict, dict]:
    fanouts = []
    wires = pins = sinks = 0
    inferred = set()
    clockless = (
        mapping.status == "complete"
        and not clock
        and any(port["direction"] in ("output", "inout") for port in mapping.ports.values())
    )
    weights = module_counts(mapping.modules, mapping.top) if mapping.modules else {}
    for name, weight in weights.items():
        module = mapping.modules[name]
        if not module["cells"] and name != mapping.top:
            continue
        wires += weight * len(module["netnames"])
        nets = {
            bit
            for net in module["netnames"].values()
            for bit in net["bits"]
            if isinstance(bit, int)
        }
        loads = Counter()
        clock_bits = set()
        for port in module["ports"].values():
            if port["direction"] in ("output", "inout"):
                loads.update(port["bits"])
        for cell in module["cells"].values():
            master = library.masters.get(cell["type"])
            if not master or master.kind not in ("comb", "buf_inv", "tie", "physical_only"):
                clockless = False
            for pin, bits in cell["connections"].items():
                if cell.get("port_directions", {}).get(pin) in ("input", "inout"):
                    loads.update(bits)
                if master and master.kind in STANDARD:
                    pins += weight * len(bits)
                if master and pin == master.clock_pin:
                    clock_bits.update(bits)
                    sinks += weight * len(bits)
        if name == mapping.top:
            inferred.update(
                n
                for n, p in module["ports"].items()
                if p["direction"] == "input" and clock_bits.intersection(p["bits"]) and n != clock
            )
        fanouts.extend([loads[bit] for bit in nets] * weight)
    fanouts.sort()

    def percentile(value: float) -> int:
        return fanouts[math.ceil(len(fanouts) * value) - 1] if fanouts else 0

    features = {
        "netCount": len(fanouts),
        "wireCount": wires,
        "fanoutP50": percentile(0.5),
        "fanoutP95": percentile(0.95),
        "fanoutMax": percentile(1),
        "highFanoutNetCount": sum(n >= HIGH_FANOUT for n in fanouts),
        "logicPinDensityPerUm2": pins / area if area else None,
    }
    clocks = {
        "declaredClocks": [clock] if clock else [],
        "inferredClocks": sorted(inferred),
        "confirmedClockless": clockless,
        "clockSinkCount": sinks,
    }
    return features, clocks


def measure(
    mapping: Mapping, library: Library, clock: str, frequency: float, *, assumed: bool
) -> dict:
    counts = _leaf_counts(mapping)
    result = _area(mapping, library, counts)
    features, clocks = _structure(mapping, library, result["mappedStdCellAreaUm2"], clock)
    features["muxCellCount"] = sum(c for n, c in counts.items() if "MX" in n or "MUX" in n)
    features["xorCellCount"] = sum(c for n, c in counts.items() if "XOR" in n)
    return {
        **result,
        "topModule": mapping.top,
        "inferredMemories": mapping.memories,
        "ports": ports(mapping.ports),
        "clocks": {**clocks, "assumedFrequencyMhz": frequency, "frequencyAssumed": assumed},
        "timing": {
            "method": "abc_mapping_proxy",
            "staAvailable": False,
            "abcDelayPs": mapping.delay_ps,
            "setupWnsNs": None,
            "holdWnsNs": None,
            "verifiedFmaxMhz": None,
        },
        "structureFeatures": features,
        "warnings": mapping.warnings,
    }
