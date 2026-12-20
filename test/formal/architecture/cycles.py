"""Tarjan's algorithm on either the module graph or its component projection."""

from collections import defaultdict
from collections.abc import Iterable

from .graph import Edge


def cycles(edges: Iterable[Edge]) -> list[tuple[str, ...]]:
    graph: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        graph[edge.source].add(edge.target)

    stack: list[str] = []
    active: set[str] = set()
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    groups = []

    def visit(source: str) -> None:
        index[source] = low[source] = len(index)
        stack.append(source)
        active.add(source)
        for target in sorted(graph[source]):
            if target not in index:
                visit(target)
                low[source] = min(low[source], low[target])
            elif target in active:
                low[source] = min(low[source], index[target])
        if low[source] == index[source]:
            group = []
            while True:
                member = stack.pop()
                active.remove(member)
                group.append(member)
                if member == source:
                    break
            if len(group) > 1 or source in graph[source]:
                groups.append(tuple(sorted(group)))

    for source in sorted(graph):
        if source not in index:
            visit(source)
    return groups
