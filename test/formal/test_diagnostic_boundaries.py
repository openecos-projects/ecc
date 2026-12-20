"""Check dependency direction even for imports inside functions and TYPE_CHECKING."""

import sys
from graphlib import TopologicalSorter
from pathlib import Path

from .imports import imports, under


def test_diagnostic_and_project_dependencies(monkeypatch):
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    paths = {
        ".".join(path.with_suffix("").parts).removesuffix(".__init__"): path
        for package in ("diagnostics", "analysis/diagnostics", "project", "cli", "data")
        for path in Path("chipcompiler", package).rglob("*.py")
    }
    core = "chipcompiler.diagnostics.core"
    workflows = "chipcompiler.diagnostics.workflows"
    modules = set(paths)
    graph = {module: imports(path, modules) for module, path in paths.items()}
    for source, targets in graph.items():
        for target in targets:
            if under(source, core):
                assert target.split(".")[0] in sys.stdlib_module_names or under(
                    target, core, "chipcompiler.utility"
                ), (source, target)
            if under(source, "chipcompiler.diagnostics", "chipcompiler.analysis.diagnostics"):
                assert not under(
                    target, "chipcompiler.cli", "chipcompiler.engine", "chipcompiler.tools"
                ), (source, target)
            if under(source, workflows, core):
                assert not under(target, "chipcompiler.compat"), (source, target)
            if under(source, "chipcompiler.project"):
                assert not under(target, "chipcompiler.cli", "chipcompiler.engine"), (
                    source,
                    target,
                )
            if under(source, "chipcompiler.data") and under(target, "chipcompiler.diagnostics"):
                assert under(target, core), (source, target)

    for packages in (
        ("chipcompiler.cli",),
        ("chipcompiler.project",),
        ("chipcompiler.diagnostics",),
        ("chipcompiler.analysis.diagnostics",),
        (
            "chipcompiler.data.step.causes",
            "chipcompiler.data.step.failure",
            "chipcompiler.data.step.failure_types",
        ),
    ):
        group = {name for name in graph if under(name, *packages)}
        TopologicalSorter({name: graph[name] & group for name in group}).prepare()
