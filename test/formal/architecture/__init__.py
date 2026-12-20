"""Static first-party dependency checks. Importing a tool is never needed for scanning."""

import ast

from .dynamic import dynamic_edges
from .graph import Graph, discover, static_edges


def build_graph() -> Graph:
    paths = discover()
    trees = {name: ast.parse(path.read_bytes(), str(path)) for name, path in paths.items()}
    modules = set(paths)
    static = set()
    for name, tree in trees.items():
        static.update(static_edges(name, tree, modules, package=paths[name].name == "__init__.py"))
    return Graph(paths, trees, static, dynamic_edges(trees))
