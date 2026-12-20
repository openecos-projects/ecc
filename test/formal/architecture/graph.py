"""The import graph includes local imports, annotations and package re-exports."""

import ast
from dataclasses import dataclass
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True, order=True)
class Edge:
    source: str
    target: str
    line: int

    def __str__(self) -> str:
        return f"{self.source}:{self.line} -> {self.target}"


def discover(root: Path = ROOT) -> dict[str, Path]:
    paths = {}
    for path in sorted((root / "chipcompiler").rglob("*.py")):
        relative = path.relative_to(root)
        if relative.parts[1] == "thirdparty":
            continue
        name = ".".join(relative.with_suffix("").parts).removesuffix(".__init__")
        assert name not in paths, f"Ambiguous module {name}"
        paths[name] = path
    return paths


def static_edges(
    source: str, tree: ast.Module, modules: set[str], *, package: bool = False
) -> set[Edge]:
    parent = source if package else source.rpartition(".")[0]
    edges = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), parent)
            targets = [
                child if (child := f"{base}.{item.name}") in modules else base
                for item in node.names
            ]
        else:
            continue
        for target in targets:
            if target.partition(".")[0] == "chipcompiler":
                edges.add(Edge(source, target, node.lineno))
    return edges


@dataclass
class Graph:
    paths: dict[str, Path]
    trees: dict[str, ast.Module]
    static: set[Edge]
    dynamic: set[Edge]

    @property
    def edges(self) -> set[Edge]:
        return self.static | self.dynamic
