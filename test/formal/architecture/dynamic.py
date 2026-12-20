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
_CHIP_FINISH = "chipcompiler.tools.klayout_tool.chip_finish"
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
    (_CHIP_FINISH, "run_chip_finish"): {
        "sealring_script": (
            'sealring_script = step_io.pdk_file(workspace, "klayout_sealring_script")'
        ),
    },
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
    "run_path",
    "resolve_name",
    "spec_from_file_location",
    "SourceFileLoader",
    "SourcelessFileLoader",
}


_LOADER_MODULES = {
    "__builtins__",
    "builtins",
    "importlib",
    "importlib.util",
    "importlib.machinery",
    "runpy",
    "pkgutil",
}


def _literal_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        left, right = _literal_name(expr.left), _literal_name(expr.right)
        if left is not None and right is not None:
            return left + right
    return None


def _loader_aliases(nodes: list[ast.AST], modules: set[str], getters: set[str]) -> None:
    """Follow simple assignments, including those in functions defined before the import."""
    bindings = []
    for node in nodes:
        if isinstance(node, ast.Assign):
            bindings.extend((target, node.value) for target in node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            bindings.append((node.target, node.value))
    while True:
        count = len(modules) + len(getters)
        for target, value in bindings:
            if not isinstance(target, ast.Name):
                continue
            if isinstance(value, ast.Name):
                if value.id in modules:
                    modules.add(target.id)
                if value.id in getters:
                    getters.add(target.id)
            elif isinstance(value, ast.Attribute):
                if value.attr == "getattr":
                    getters.add(target.id)
                if ast.unparse(value) in _LOADER_MODULES:
                    modules.add(target.id)
        if count == len(modules) + len(getters):
            return


def imports(tree: ast.Module) -> Iterator[tuple[str, str, ast.Call]]:
    """Resolve renamed loaders and reject indirect access through loader namespaces."""
    names = {name: name for name in _LOADERS}
    modules = set(_LOADER_MODULES)
    getters = {"getattr"}
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name in _LOADER_MODULES:
                    modules.add(item.asname or item.name)
        if isinstance(node, ast.ImportFrom) and node.module in _LOADER_MODULES:
            for item in node.names:
                assert item.name != "*", f"Cannot resolve wildcard loader on line {node.lineno}"
                alias = item.asname or item.name
                if item.name in _LOADERS:
                    names[alias] = item.name
                elif item.name == "getattr":
                    getters.add(alias)
                elif f"{node.module}.{item.name}" in _LOADER_MODULES:
                    modules.add(alias)
    _loader_aliases(list(parents), modules, getters)
    for node in parents:
        if isinstance(node, ast.Call) and len(node.args) >= 2:
            fn = node.func
            if (isinstance(fn, ast.Name) and fn.id in getters) or (
                isinstance(fn, ast.Attribute) and fn.attr == "getattr"
            ):
                name = _literal_name(node.args[1])
                root = node.args[0]
                while isinstance(root, ast.Attribute):
                    root = root.value
                if name in _LOADERS or (
                    isinstance(root, ast.Name) and root.id in modules and name is None
                ):
                    raise AssertionError(f"Indirect dynamic loader at line {node.lineno}")
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in names:
            loader = names[node.id]
        elif isinstance(node, ast.Attribute) and node.attr in _LOADERS:
            loader = node.attr
        else:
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
        yield getattr(enclosing, "name", "<module>"), loader, call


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


def _external_sealring(tree: ast.Module, call: ast.Call) -> bool:
    """Only the unmodified PDK script argument may reach run_path."""
    expected = ast.parse('runpy.run_path(str(script_path), run_name="__main__")', mode="eval")
    if ast.dump(call) != ast.dump(expected.body):
        return False
    helpers = [
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_run_sealring_script"
    ]
    if len(helpers) != 1:
        return False
    helper = helpers[0]
    if not any(arg.arg == "script_path" for arg in helper.args.kwonlyargs):
        return False
    if any(
        isinstance(n, ast.Name) and n.id == "script_path" and isinstance(n.ctx, ast.Store)
        for n in ast.walk(helper)
    ):
        return False
    caller = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_chip_finish"),
        None,
    )
    if caller is None:
        return False
    references = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == helper.name]
    if len(references) != 1:
        return False
    calls = [n for n in ast.walk(caller) if isinstance(n, ast.Call) and n.func is references[0]]
    if not calls or not any(
        kw.arg == "script_path"
        and isinstance(kw.value, ast.Name)
        and kw.value.id == "sealring_script"
        for kw in calls[0].keywords
    ):
        return False
    _check_bindings(tree, _CHIP_FINISH, caller.name, calls[0].lineno)
    return True


def loader_sites(source: str, tree: ast.Module) -> dict[str, int]:
    found = {}
    external_script = False
    for function, loader, call in imports(tree):
        label = f"{source}:{call.lineno} {ast.unparse(call)}"
        if loader == "run_path":
            assert (
                source == _CHIP_FINISH
                and function == "_run_sealring_script"
                and not external_script
                and _external_sealring(tree, call)
            ), f"Undeclared dynamic import {label}"
            external_script = True
            continue
        assert len(call.args) == 1 and not call.keywords, f"Undeclared dynamic import {label}"
        arg = call.args[0]
        if (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and not arg.value.startswith(".")
            and arg.value.partition(":")[0].partition(".")[0] != "chipcompiler"
        ):
            continue
        expected = SITES.get((source, function))
        assert loader == "import_module" and expected and function not in found, (
            f"Undeclared dynamic import {label}"
        )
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
