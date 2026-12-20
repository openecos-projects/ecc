"""Enforce storage ownership and the old import paths used for fault injection."""

import ast
from graphlib import TopologicalSorter
from importlib import import_module
from pathlib import Path

from .imports import imports, under

# These paths must share the canonical module's globals, including patched I/O.
_STORAGE_ALIASES = {
    "data.flow.ledger": "storage.ledger.writer",
    "data.flow.ledger_support": "storage.ledger.locking",
    "data.step.results": "storage.ledger.results",
    "engine.interrupted_run": "storage.ledger.recovery",
    "engine.step.artifact_publication": "storage.artifacts.publication",
    "engine.storage.commit": "storage.generation.commit",
    "engine.storage.gc": "storage.generation.gc",
    "engine.storage.generations": "storage.generation.store",
    "engine.storage.nfs_probe": "storage.generation.nfs",
    "engine.storage.pin_registry": "storage.generation.pins",
    "engine.storage.schema_probe": "storage.schema",
    "engine.storage.seal": "storage.generation.seal",
    "engine.storage.seal_cleanup": "storage.generation.cleanup",
    "storage.recovery": "storage.ledger.recovery",
    **{
        f"data.step.generation_{name}": f"storage.generation.{name}"
        for name in ("lock", "tree", "staging", "verify")
    },
}
_ALIASES = {
    **_STORAGE_ALIASES,
    "data.flow.options": "storage.ledger.options",
    "data.workspace.execution": "storage.ledger.options",
    "data.handshake.files": "storage.artifacts.handshake",
    "params.targets": "data.parameter_targets",
    "rtl2gds.builder": "data.flow.selection",
    **{
        f"data.handshake.{name}": f"storage.artifacts.{name}"
        for name in ("request", "response", "readiness", "stale")
    },
}
# These public entry points also expose domain records and read-only codecs.
_EXPORTS = {
    "data.workspace": {"storage.workspace"},
    "data.workspace.loader": {"storage.workspace"},
    "data.handshake": {
        "storage.artifacts.handshake",
        "storage.artifacts.readiness",
        "storage.artifacts.request",
        "storage.artifacts.response",
        "storage.artifacts.stale",
    },
}


def _check_exports(path: Path, *, alias: bool) -> None:
    for node in ast.parse(path.read_bytes(), filename=str(path)).body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            assert isinstance(node.value.value, str)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            assert all(item.name != "*" for item in node.names)
        else:
            assert isinstance(node, ast.Assign) and len(node.targets) == 1, (path, node.lineno)
            if ast.unparse(node.targets[0]) == "__all__":
                names = ast.literal_eval(node.value)
                assert isinstance(names, list) and all(isinstance(name, str) for name in names)
            else:
                assert alias and ast.unparse(node.targets[0]) == "sys.modules[__name__]"
                assert isinstance(node.value, ast.Name)


def test_storage_module_identity():
    for old, target in _ALIASES.items():
        assert import_module(f"chipcompiler.{old}") is import_module(f"chipcompiler.{target}")


def test_data_and_storage_dependencies(monkeypatch):
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    paths = {
        ".".join(path.with_suffix("").parts).removesuffix(".__init__"): path
        for package in Path("chipcompiler").iterdir()
        if package.is_dir() and package.name != "thirdparty"
        for path in package.rglob("*.py")
    }
    modules = set(paths)
    facades = {**_EXPORTS, **{old: {target} for old, target in _ALIASES.items()}}
    graph = {}
    for module, path in paths.items():
        source = module.removeprefix("chipcompiler.")
        deps = {
            name.removeprefix("chipcompiler.")
            for name in imports(path, modules)
            if name.startswith("chipcompiler.")
        }
        assert not deps.intersection(_STORAGE_ALIASES), (
            source,
            deps.intersection(_STORAGE_ALIASES),
        )
        if source not in facades and not under(source, "data", "storage"):
            continue
        graph[source] = deps
        if source in facades:
            _check_exports(path, alias=source in _ALIASES)
            exported = deps if source in _ALIASES else {t for t in deps if not under(t, "data")}
            assert exported == facades[source], source
        else:
            assert not deps.intersection(_ALIASES), source
            if source != "data":  # Public exports include the workspace entry points.
                assert not deps.intersection(_EXPORTS), source
            for target in deps:
                assert not under(
                    target, "engine", "cli", "project", "analysis", "params", "rtl2gds"
                ), (source, target)
                if under(source, "data"):
                    assert not under(target, "storage"), (source, target)
                else:
                    assert not under(target, "tools", "replay"), (source, target)
    # Include the compatibility exports in the graph, even across the two packages.
    TopologicalSorter(graph).prepare()
