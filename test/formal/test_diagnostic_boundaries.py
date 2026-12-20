"""Check dependency direction even for imports inside functions and TYPE_CHECKING."""

import ast
import sys
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path


def _imports(path: Path, modules: set[str]) -> set[str]:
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


def _under(module: str, *packages: str) -> bool:
    return any(module == package or module.startswith(package + ".") for package in packages)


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
    graph = {module: _imports(path, modules) for module, path in paths.items()}
    for source, targets in graph.items():
        for target in targets:
            if _under(source, core):
                assert target.split(".")[0] in sys.stdlib_module_names or _under(
                    target, core, "chipcompiler.utility"
                ), (source, target)
            if _under(source, "chipcompiler.diagnostics", "chipcompiler.analysis.diagnostics"):
                assert not _under(
                    target, "chipcompiler.cli", "chipcompiler.engine", "chipcompiler.tools"
                ), (source, target)
            if _under(source, workflows, core):
                assert not _under(target, "chipcompiler.compat"), (source, target)
            if _under(source, "chipcompiler.project"):
                assert not _under(target, "chipcompiler.cli", "chipcompiler.engine"), (
                    source,
                    target,
                )
            if _under(source, "chipcompiler.data") and _under(target, "chipcompiler.diagnostics"):
                assert _under(target, core), (source, target)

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
        group = {name for name in graph if _under(name, *packages)}
        TopologicalSorter({name: graph[name] & group for name in group}).prepare()
