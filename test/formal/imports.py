"""Resolve source imports, including relative, local and type-only imports."""

import ast
from importlib.util import resolve_name
from pathlib import Path


def imports(path: Path, modules: set[str]) -> set[str]:
    package = ".".join(path.parent.parts)
    targets = set()
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                child = f"{base}.{alias.name}"
                targets.add(child if child in modules else base)
    return targets


def under(module: str, *packages: str) -> bool:
    return any(module == package or module.startswith(package + ".") for package in packages)
