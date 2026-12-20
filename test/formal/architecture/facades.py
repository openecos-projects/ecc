"""Validate the syntax, import origins, and bindings of every compatibility path."""

import ast
import tomllib
from importlib.util import resolve_name
from pathlib import Path

# Module aliases share all globals with their target, including patched I/O.
ALIASES = {
    "cli.inspection.qor_evidence": "analysis.diagnostics.qor",
    "cli.project.manifest": "project.records.manifest",
    "cli.project.manifest_write": "project.manifest_write",
    "data.flow.ledger": "storage.ledger.writer",
    "data.flow.ledger_support": "storage.ledger.locking",
    "data.flow.options": "storage.ledger.options",
    "data.handshake.files": "storage.artifacts.handshake",
    "data.handshake.readiness": "storage.artifacts.readiness",
    "data.handshake.request": "storage.artifacts.request",
    "data.handshake.response": "storage.artifacts.response",
    "data.handshake.stale": "storage.artifacts.stale",
    "data.step.generation_lock": "storage.generation.lock",
    "data.step.generation_staging": "storage.generation.staging",
    "data.step.generation_tree": "storage.generation.tree",
    "data.step.generation_verify": "storage.generation.verify",
    "data.step.results": "storage.ledger.results",
    "data.workspace.execution": "storage.ledger.options",
    "diagnostics.semantics": "compat.native.hierarchy",
    "engine.interrupted_run": "storage.ledger.recovery",
    "engine.memory": "runtime.supervisor.memory",
    "engine.resource_observation": "runtime.supervisor.observation",
    "engine.step.artifact_publication": "storage.artifacts.publication",
    "engine.step.managed": "runtime.supervisor.managed",
    "engine.step.repro": "runtime.supervisor.repro",
    "engine.step.result_validation": "runtime.supervisor.validation",
    "engine.storage.commit": "storage.generation.commit",
    "engine.storage.gc": "storage.generation.gc",
    "engine.storage.generations": "storage.generation.store",
    "engine.storage.nfs_probe": "storage.generation.nfs",
    "engine.storage.pin_registry": "storage.generation.pins",
    "engine.storage.schema_probe": "storage.schema",
    "engine.storage.seal": "storage.generation.seal",
    "engine.storage.seal_cleanup": "storage.generation.cleanup",
    "engine.subflow_events": "runtime.worker.events",
    "engine.worker": "runtime.worker.process",
    "params.targets": "data.parameter_targets",
    "project.import_journal": "project.records.import_journal",
    "project.journal": "project.records.journal",
    "project.locking": "project.records.locking",
    "project.manifest": "project.records.manifest",
    "project.mpc.legacy_spec": "project.records.mpc.legacy_spec",
    "project.mpc.mpc66_v1": "project.records.mpc.mpc66_v1",
    "project.mpc.registry": "project.records.mpc.registry",
    "project.mpc.types": "project.records.mpc.types",
    "rtl2gds.builder": "data.flow.selection",
    "storage.recovery": "storage.ledger.recovery",
    "tools.protocol": "runtime.spi.tool",
    "tools.termination_canonical": "runtime.protocol.canonical",
    "tools.termination_records": "runtime.protocol.termination",
}
EXPORTS: dict[str, dict[str, str]] = tomllib.loads(
    Path(__file__).with_suffix(".toml").read_text(encoding="utf-8")
)["exports"]
FACADES = frozenset(f"chipcompiler.{name}" for name in ALIASES.keys() | EXPORTS.keys())


def expected_bindings(name: str) -> dict[str, str]:
    bindings = {}
    for origin, entries in EXPORTS[name].items():
        for entry in entries.split():
            symbol, _, rename = entry.partition(":")
            key = rename or symbol
            assert key not in bindings, (name, key)
            bindings[key] = f"chipcompiler.{origin}.{symbol}"
    return bindings


def validate_facade(module: str, tree: ast.Module, *, package: bool = False) -> None:
    """Recognize a closed grammar. Even imports must have their registered origins."""
    name = module.removeprefix("chipcompiler.")
    parent = module if package else module.rpartition(".")[0]
    target = f"chipcompiler.{ALIASES[name]}" if name in ALIASES else None
    bindings = {}
    exported = None
    imported_sys = False
    aliased = False
    for pos, node in enumerate(tree.body):
        at = f"{module}:{node.lineno}"
        if pos == 0 and isinstance(node, ast.Expr) and ast.get_docstring(tree) is not None:
            continue
        if isinstance(node, ast.Import):
            assert target and not imported_sys and ast.unparse(node) == "import sys", at
            imported_sys = True
        elif isinstance(node, ast.ImportFrom):
            origin = resolve_name("." * node.level + (node.module or ""), parent)
            for entry in node.names:
                key = entry.asname or entry.name
                assert entry.name != "*" and key not in {"sys", "__name__", "__all__"}, at
                assert key not in bindings, (at, key)
                bindings[key] = f"{origin}.{entry.name}"
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            dest = ast.unparse(node.targets[0])
            if dest == "__all__":
                assert exported is None and isinstance(node.value, (ast.Tuple, ast.List)), at
                assert all(
                    isinstance(e, ast.Constant) and isinstance(e.value, str)
                    for e in node.value.elts
                ), at
                exported = ast.literal_eval(node.value)
            else:
                assert target and imported_sys and dest == "sys.modules[__name__]", at
                assert pos == len(tree.body) - 1 and isinstance(node.value, ast.Name), at
                assert bindings.pop(node.value.id, None) == target, (at, target)
                aliased = True
        else:
            raise AssertionError(f"{at} unexpected {type(node).__name__} in facade")

    if target:
        assert aliased, f"{module} must preserve identity with {target}"
        assert bindings == {key: f"{target}.{key}" for key in bindings}, module
    else:
        assert bindings == expected_bindings(name), module
    if exported is not None:
        assert sorted(exported) == sorted(bindings), module
