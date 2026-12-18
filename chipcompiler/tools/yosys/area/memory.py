"""Admission policy at the Yosys coarse/fine boundary."""

from collections import Counter
from dataclasses import dataclass
from graphlib import TopologicalSorter

from .library import Library


@dataclass(frozen=True)
class Limits:
    single_kibit: int
    total_kibit: int
    expanded_ff_bits: int


def module_counts(modules: dict, top: str) -> Counter[str]:
    """Weight each reachable module by its multiplicity without unrolling hierarchy."""
    children = {
        name: Counter(c["type"] for c in module["cells"].values() if c["type"] in modules)
        for name, module in modules.items()
    }
    counts = Counter({top: 1})
    for name in reversed(tuple(TopologicalSorter(children).static_order())):
        for child, instances in children[name].items():
            counts[child] += counts[name] * instances
    return +counts


def _number(value: str | int) -> int:
    return int(value, 2) if isinstance(value, str) else value


def inventory(
    modules: dict, top: str, library: Library, limits: Limits
) -> tuple[list[dict], list[str], bool]:
    areas = [
        m.area
        for name, m in library.masters.items()
        if m.kind == "ff" and m.area and name.startswith(("DFF", "SDFF"))
    ]
    memories = []
    warnings = []
    total = 0
    largest = 0
    for module, count in module_counts(modules, top).items():
        for name, cell in modules[module]["cells"].items():
            if cell["type"] not in {"$mem", "$mem_v2"}:
                continue
            params = cell["parameters"]
            width, size = _number(params["WIDTH"]), _number(params["SIZE"])
            # Python integers are arbitrary precision, including the aggregate.
            bits = width * size
            total += bits * count
            largest = max(largest, bits)
            init = params.get("INIT", "")
            memories.append(
                {
                    "module": module,
                    "name": name,
                    "type": cell["type"],
                    "count": count,
                    "width": width,
                    "size": size,
                    "bits": bits,
                    "readPorts": _number(params["RD_PORTS"]),
                    "writePorts": _number(params["WR_PORTS"]),
                    "clkEnable": params.get("CLK_ENABLE"),
                    "rdClkEnable": params.get("RD_CLK_ENABLE"),
                    "wrClkEnable": params.get("WR_CLK_ENABLE"),
                    "hasInit": "0" in init or "1" in init,
                    "ffOnlyAreaLowerBoundUm2": {"min": bits * min(areas), "max": bits * max(areas)}
                    if areas
                    else None,
                }
            )
    if largest > 8 * 1024:
        warnings.append("LARGE_INFERRED_MEMORY")
    if total > 16 * 1024:
        warnings.append("LARGE_AGGREGATE_MEMORY")
    stop = (
        largest > limits.single_kibit * 1024
        or total > limits.total_kibit * 1024
        or total > limits.expanded_ff_bits
    )
    return memories, warnings, stop
