"""Expand ECC's declared dynamic imports without importing any tool implementation."""

import ast
import json
import tomllib
from collections.abc import Iterator

from chipcompiler.data.tool.descriptors import TOOLS

from .graph import ROOT, Edge

TOOLS_ROOT = ROOT / "chipcompiler/tools"
REGISTRY = "chipcompiler.tools.registry"
KLAYOUT = "chipcompiler.tools.klayout_tool.runner"
BUILD_MODULE = "chipcompiler._build_info"

# An entry matches the enclosing function and the exact expression at its load site.
SITES = {
    (REGISTRY, "_import_symbol"): "mod_name",
    (REGISTRY, "load_tool"): 'f"chipcompiler.tools.{module_name}"',
    (REGISTRY, "load_builder"): 'f"chipcompiler.tools.{module_name}.builder"',
    (KLAYOUT, "run_step"): "module_name",
    ("chipcompiler.utility.version", "build_identity"): repr(BUILD_MODULE),
}
# Each variable reaching a designated loader must still come from its declared source.
_BINDINGS = {
    (REGISTRY, "_import_symbol"): {
        "mod_name": "mod_name, attr_name = _assert_trusted_entrypoint(tool_id, entrypoint)"
    },
    (REGISTRY, "load_tool"): {
        "identity": "identity = _module_identity(name, extra_manifests=extra_manifests)",
        "module_name": "module_name, _spec = identity",
    },
    (REGISTRY, "load_builder"): {
        "identity": "identity = _module_identity(name)",
        "module_name": "module_name, _spec = identity",
    },
    (KLAYOUT, "run_step"): {"module_name": "module_name, func_name = _STEP_HANDLERS[step.name]"},
}
_LOADERS = {
    "__import__",
    "import_module",
    "run_module",
    "spec_from_file_location",
    "SourceFileLoader",
    "SourcelessFileLoader",
}


def imports(tree: ast.Module) -> Iterator[tuple[str, ast.Call]]:
    """Catch renamed imports too. Do not allow passing a loader around as a value."""
    names = set(_LOADERS)
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
        if isinstance(node, ast.ImportFrom) and node.module in {
            "builtins",
            "importlib",
            "importlib.util",
            "importlib.machinery",
            "runpy",
        }:
            for item in node.names:
                assert item.name != "*", f"Cannot resolve wildcard loader on line {node.lineno}"
                if item.name in _LOADERS:
                    names.add(item.asname or item.name)
    for node in parents:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) > 1
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in _LOADERS
        ):
            raise AssertionError(f"Indirect dynamic loader at line {node.lineno}")
        direct = isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in names
        qualified = isinstance(node, ast.Attribute) and node.attr in _LOADERS
        if not (direct or qualified):
            continue
        call = parents[node]
        assert isinstance(call, ast.Call) and call.func is node, (
            f"Indirect use of {ast.unparse(node)} at line {node.lineno}"
        )
        enclosing = parents[call]
        while enclosing in parents and not isinstance(
            enclosing, (ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            enclosing = parents[enclosing]
        yield getattr(enclosing, "name", "<module>"), call


def _check_bindings(tree: ast.Module, source: str, function: str, line: int) -> None:
    contract = _BINDINGS.get((source, function))
    if not contract:
        return
    definitions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == function]
    assert len(definitions) == 1, (source, function)
    definition = definitions[0]
    for name, statement in contract.items():
        writes = [
            n
            for n in ast.walk(definition)
            if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store)
        ]
        label = f"{source}:{line} unverified source for {name}"
        assert len(writes) == 1 and writes[0].lineno < line, label
        expected = ast.dump(ast.parse(statement).body[0])
        assert any(ast.dump(n) == expected for n in definition.body), label


def loader_sites(source: str, tree: ast.Module) -> dict[str, int]:
    found = {}
    for function, call in imports(tree):
        label = f"{source}:{call.lineno} {ast.unparse(call)}"
        assert len(call.args) == 1 and not call.keywords, label
        arg = call.args[0]
        if (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and not arg.value.startswith(".")
            and arg.value.partition(".")[0] != "chipcompiler"
        ):
            continue
        expected = SITES.get((source, function))
        assert expected and function not in found, f"Undeclared dynamic import {label}"
        assert ast.dump(arg) == ast.dump(ast.parse(expected, mode="eval").body), label
        _check_bindings(tree, source, function, call.lineno)
        found[function] = call.lineno
    return found


def tool_manifests() -> dict[str, dict]:
    return {
        path.parent.name: tomllib.loads(path.read_text(encoding="utf-8"))
        for path in sorted(TOOLS_ROOT.glob("*/tool.toml"))
    }


def check_packages() -> None:
    from chipcompiler.data.types import ToolName
    from chipcompiler.tools.build_tool_index import build_tool_index

    packages = {p.parent.name for p in TOOLS_ROOT.glob("*/__init__.py")} - {"utility"}
    manifests = tool_manifests()
    assert set(TOOLS) == set(ToolName)
    assert packages == set(manifests) == {spec.module for spec in TOOLS.values()}
    assert {package: m["tool_id"] for package, m in manifests.items()} == {
        spec.module: key.value for key, spec in TOOLS.items()
    }
    index = json.loads((TOOLS_ROOT / "tool-index.v1.json").read_text(encoding="utf-8"))
    assert build_tool_index(TOOLS_ROOT) == index


def _symbol(trees: dict[str, ast.Module], prefix: str, value: str) -> str:
    module, sep, name = value.partition(":")
    assert sep and module.startswith(prefix + ".") and module in trees, value
    assert any(
        isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name == name
        for n in trees[module].body
    ), f"Unknown dispatch target {value}"
    return module


def _handlers(tree: ast.Module) -> Iterator[str]:
    # The only uses of the literal table are membership testing and dispatch.
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Name) and child.id == "_STEP_HANDLERS":
                declared = isinstance(node, ast.AnnAssign) and node.target is child
                read = isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load)
                assert declared or read or isinstance(node, ast.Compare), ast.unparse(node)
    tables = [
        node.value
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "_STEP_HANDLERS"
    ]
    assert len(tables) == 1 and isinstance(tables[0], ast.Dict) and tables[0].values
    for entry in tables[0].values:
        assert isinstance(entry, ast.Tuple) and len(entry.elts) == 2, ast.unparse(entry)
        module, name = ast.literal_eval(entry)
        yield f"{module}:{name}"


def dynamic_edges(trees: dict[str, ast.Module]) -> set[Edge]:
    sites = {
        (source, func): line
        for source, tree in trees.items()
        for func, line in loader_sites(source, tree).items()
    }
    assert sites.keys() == SITES.keys(), f"Changed loaders {sites.keys() ^ SITES.keys()}"
    result = set()

    def add(source: str, function: str, target: str) -> None:
        assert target in trees or target == BUILD_MODULE, f"Missing dynamic target {target}"
        result.add(Edge(source, target, sites[source, function]))

    for spec in TOOLS.values():
        package = f"chipcompiler.tools.{spec.module}"
        add(REGISTRY, "load_tool", package)
        builder = _symbol(trees, package, f"{package}.builder:build_step")
        add(REGISTRY, "load_builder", builder)
    for package, manifest in tool_manifests().items():
        entries = {manifest["entry"]}
        for provision in manifest["provides"]:
            entries.update(provision[k] for k in ("extractor", "fallback") if k in provision)
        for entry in entries:
            add(REGISTRY, "_import_symbol", _symbol(trees, f"chipcompiler.tools.{package}", entry))
    for entry in _handlers(trees[KLAYOUT]):
        add(KLAYOUT, "run_step", _symbol(trees, "chipcompiler.tools.klayout_tool", entry))
    add("chipcompiler.utility.version", "build_identity", BUILD_MODULE)
    return result
