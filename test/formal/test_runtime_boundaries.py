"""Keep supervision independent of persistence, tool adapters and orchestration."""

import sys
from graphlib import TopologicalSorter
from importlib import import_module
from pathlib import Path

from .imports import check_exports, imports, under

_ALIASES = {
    "engine.step.managed": "runtime.supervisor.managed",
    "engine.step.result_validation": "runtime.supervisor.validation",
    "engine.step.repro": "runtime.supervisor.repro",
    "engine.memory": "runtime.supervisor.memory",
    "engine.resource_observation": "runtime.supervisor.observation",
    "engine.worker": "runtime.worker.process",
    "engine.subflow_events": "runtime.worker.events",
    "tools.protocol": "runtime.spi.tool",
    "tools.termination_records": "runtime.protocol.termination",
    "tools.termination_canonical": "runtime.protocol.canonical",
}


def test_runtime_module_identity():
    for old, target in _ALIASES.items():
        assert import_module(f"chipcompiler.{old}") is import_module(f"chipcompiler.{target}")


def test_runtime_and_engine_dependencies(monkeypatch):
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    paths = {
        ".".join(path.with_suffix("").parts).removesuffix(".__init__"): path
        for path in Path("chipcompiler").rglob("*.py")
        if "thirdparty" not in path.parts
    }
    modules = set(paths)
    graphs = {"runtime": TopologicalSorter(), "engine": TopologicalSorter()}
    for module, path in paths.items():
        source = module.removeprefix("chipcompiler.")
        targets = imports(path, modules)
        if source == "engine.step.arbitration":
            # Installer conformance loads this file directly, outside the package.
            assert {name.partition(".")[0] for name in targets} <= sys.stdlib_module_names
        deps = {
            name.removeprefix("chipcompiler.")
            for name in targets
            if name.startswith("chipcompiler.")
        }
        assert not deps.intersection(_ALIASES), (source, deps.intersection(_ALIASES))
        if source in _ALIASES:
            check_exports(path, alias=True)
            assert deps == {_ALIASES[source]}, source
        for target in deps:
            if under(source, "runtime"):
                assert under(target, "runtime", "utility", "data", "diagnostics.core"), (
                    source,
                    target,
                )
            if under(source, "tools"):
                assert not under(target, "engine"), (source, target)
            if under(source, "storage", "data"):
                assert not under(target, "runtime"), (source, target)
        package = source.partition(".")[0]
        if package in graphs:
            graphs[package].add(source, *(dep for dep in deps if under(dep, package)))

    for graph in graphs.values():
        graph.prepare()
