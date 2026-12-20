"""Owners of implementation packages and precisely enumerated compatibility files."""

from collections.abc import Iterable
from dataclasses import dataclass

from .facades import FACADES
from .graph import Edge


@dataclass(frozen=True)
class Owner:
    layer: int
    component: str

    def __str__(self) -> str:
        return f"{self.component} [L{self.layer}]"


FOUNDATION = Owner(0, "foundation")
INTERFACES = Owner(5, "interfaces")
PACKAGES = {
    "utility": FOUNDATION,
    "diagnostics.core": FOUNDATION,
    "data": Owner(1, "data"),
    **{
        name: Owner(2, name)
        for name in (
            "analysis",
            "params",
            "project.records",
            "replay",
            "rtl2gds",
            "runtime",
            "storage",
        )
    },
    "tools": Owner(3, "tools"),
    "project": Owner(3, "project"),
    "engine": Owner(4, "engine"),
    "diagnostics.workflows": Owner(4, "diagnostics.workflows"),
    "cli": INTERFACES,
    "compat": INTERFACES,
}


def owner(module: str) -> Owner:
    if module in FACADES:
        return INTERFACES
    if module in {
        "chipcompiler",
        "chipcompiler.diagnostics",
        "chipcompiler._build_info",
        "chipcompiler.pyinstaller_utils",
        "chipcompiler.update_check",
    }:
        return FOUNDATION
    assert module.startswith("chipcompiler."), module
    path = module.removeprefix("chipcompiler.")
    while path:
        if path in PACKAGES:
            return PACKAGES[path]
        path = path.rpartition(".")[0]
    raise AssertionError(f"Unclassified first-party module {module}")


def component_edges(edges: Iterable[Edge]) -> set[Edge]:
    return {
        Edge(owner(e.source).component, owner(e.target).component, e.line)
        for e in edges
        if owner(e.source) != owner(e.target)
    }


def violations(edges: Iterable[Edge], *, peers: bool) -> list[str]:
    errors = []
    for edge in sorted(edges):
        src, dst = owner(edge.source), owner(edge.target)
        invalid = (src.layer == dst.layer and src != dst) if peers else src.layer < dst.layer
        if invalid:
            errors.append(f"{edge} ({src} -> {dst})")
    return errors
