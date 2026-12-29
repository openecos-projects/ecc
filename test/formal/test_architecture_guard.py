"""Keep every first-party import on the six-layer DAG, including lazy and typed imports."""

import ast
import os
import subprocess
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from .architecture import build_graph
from .architecture.cycles import cycles
from .architecture.dynamic import BUILD_MODULE, KLAYOUT, check_packages, loader_sites
from .architecture.facades import ALIASES, FACADES, validate_facade
from .architecture.graph import ROOT, Edge, Graph, static_edges
from .architecture.ownership import component_edges, owner, violations


@pytest.fixture(scope="module")
def graph() -> Graph:
    return build_graph()


def test_all_first_party_modules_have_an_owner(graph: Graph):
    assert graph.paths
    for name in graph.paths:
        owner(name)
    assert not {e.target for e in graph.edges} - graph.paths.keys() - {BUILD_MODULE}


def test_no_upward_imports(graph: Graph):
    errors = violations(graph.edges, peers=False)
    assert not errors, "\n".join(errors)


def test_no_cross_component_peer_imports(graph: Graph):
    errors = violations(graph.edges, peers=True)
    assert not errors, "\n".join(errors)


def test_component_graph_is_acyclic(graph: Graph):
    assert cycles(component_edges(graph.edges)) == []


def test_module_graph_is_acyclic(graph: Graph):
    groups = cycles(graph.edges)
    if groups:
        witnesses = [
            str(e)
            for e in sorted(graph.edges)
            if any(e.source in group and e.target in group for group in groups)
        ]
        pytest.fail("Cyclic module dependencies\n" + "\n".join(witnesses))


def test_facades_are_declarative(graph: Graph):
    assert graph.paths.keys() >= FACADES
    for name, tree in graph.trees.items():
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.ctx, ast.Store)
                and ast.unparse(node) == "sys.modules[__name__]"
            ):
                assert name.removeprefix("chipcompiler.") in ALIASES, name
    for name in sorted(FACADES):
        validate_facade(name, graph.trees[name], package=graph.paths[name].name == "__init__.py")


def test_production_never_imports_compatibility_facades(graph: Graph):
    blocked = [str(e) for e in sorted(graph.edges) if e.target in FACADES]
    assert not blocked, "\n".join(blocked)


def test_dynamic_imports_respect_ownership(graph: Graph):
    assert graph.dynamic
    for peers in (True, False):
        errors = violations(graph.dynamic, peers=peers)
        assert not errors, "\n".join(errors)


def test_tool_package_discovery_matches_registry():
    check_packages()


def _branch_base() -> str | None:
    override = os.environ.get("ECC_ARCHITECTURE_BASE")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    for ref in (override,) if override else ("origin/main", "main"):
        result = subprocess.run(
            ["git", "merge-base", "HEAD", ref], cwd=ROOT, capture_output=True, text=True
        )
        if result.returncode == 0:
            base = result.stdout.strip()
            if base != head:
                return base
            break
    else:
        if override:
            pytest.fail(f"Cannot find merge base with ECC_ARCHITECTURE_BASE={override}")
    # A main-branch build can already be at origin/main. Include the committed tip.
    parent = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^"], cwd=ROOT, capture_output=True, text=True
    )
    fallback = "HEAD^" if parent.returncode == 0 else "all tracked files"
    warnings.warn(f"No earlier branch merge base available, checking {fallback}", stacklevel=2)
    return parent.stdout.strip() or None


def changed_python_files() -> set[Path]:
    def paths(*args: str) -> set[Path]:
        output = subprocess.check_output(["git", *args, "-z", "--", "*.py"], cwd=ROOT)
        return {ROOT / os.fsdecode(p) for p in output.split(b"\0") if p}

    files = paths("ls-files", "--others", "--exclude-standard")
    base = _branch_base()
    if base is None:
        files.update(paths("ls-files"))
    else:
        files.update(paths("diff", "--name-only", "--diff-filter=ACMRT", base))
    return {path for path in files if path.is_file()}


def test_all_first_party_production_files_are_below_700_lines(graph: Graph):
    oversized = {
        str(path.relative_to(ROOT)): lines
        for path in sorted(graph.paths.values())
        if (lines := len(path.read_bytes().splitlines())) >= 700
    }
    assert not oversized, oversized


def test_architecture_guard_modules_are_below_400_lines():
    guard_files = [
        Path(__file__).resolve(),
        *sorted((ROOT / "test/formal/architecture").glob("*.py")),
    ]
    oversized = {
        str(path.relative_to(ROOT)): lines
        for path in guard_files
        if (lines := len(path.read_bytes().splitlines())) >= 400
    }
    assert not oversized, oversized


def test_changed_python_files_are_below_700_lines():
    oversized = {}
    for path in changed_python_files():
        limit = (
            400
            if path == Path(__file__).resolve() or path.parent == ROOT / "test/formal/architecture"
            else 700
        )
        if (lines := len(path.read_bytes().splitlines())) >= limit:
            oversized[str(path.relative_to(ROOT))] = lines
    assert not oversized, oversized


def test_all_first_party_modules_cold_import_cleanly(graph: Graph):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}

    def cold_import(module: str) -> str:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", f"import {module}"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        return f"{module} ({proc.returncode}): {proc.stderr}" if proc.returncode else ""

    with ThreadPoolExecutor(max_workers=8) as pool:
        failures = [error for error in pool.map(cold_import, graph.paths) if error]
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize(
    ("code", "target"),
    [
        ("import chipcompiler.tools.eda", "chipcompiler.tools.eda"),
        ("def f():\n    from ..tools import registry", "chipcompiler.tools.registry"),
        ("if TYPE_CHECKING:\n    from chipcompiler.engine import run", "chipcompiler.engine"),
    ],
)
def test_guard_rejects_upward_import(code, target):
    edges = static_edges("chipcompiler.data.example", ast.parse(code), {target})
    assert edges == {Edge("chipcompiler.data.example", target, len(code.splitlines()))}
    assert violations(edges, peers=False)


def test_guard_rejects_peer_import():
    edges = static_edges(
        "chipcompiler.runtime.worker", ast.parse("import chipcompiler.storage"), set()
    )
    assert violations(edges, peers=True)


def test_guard_rejects_two_module_cycle():
    a, b = "chipcompiler.data.a", "chipcompiler.data.b"
    edges = static_edges(a, ast.parse("from . import b"), {a, b})
    edges.update(static_edges(b, ast.parse("from . import a"), {a, b}))
    assert cycles(edges) == [(a, b)]


@pytest.mark.parametrize(
    "extra",
    [
        "def run(): pass",
        "from chipcompiler.data.tool.model import *",
        "if True: run()",
        "__all__ = build_exports()",
    ],
)
def test_guard_rejects_non_declarative_facade(extra):
    name = "chipcompiler.data.step_config_reads"
    facade = (ROOT / "chipcompiler/data/step_config_reads.py").read_text(encoding="utf-8")
    validate_facade(name, ast.parse(facade))
    with pytest.raises(AssertionError):
        validate_facade(name, ast.parse(facade + "\n" + extra))


@pytest.mark.parametrize(
    "code",
    [
        "import importlib as lib\nlib.import_module(f'chipcompiler.tools.{name}')",
        "from importlib import import_module as load\nload(name)",
        "__import__('chipcompiler.tools.registry')",
        "import pkgutil as p\np.resolve_name('chipcompiler.tools:registry')",
        "from pkgutil import resolve_name as load\nload('chipcompiler:tools')",
        "import runpy\nrunpy.run_path('chipcompiler/tools/registry.py')",
        "from runpy import run_path as load\nload('/chipcompiler/cli/app.py', run_name='__main__')",
    ],
)
def test_guard_rejects_arbitrary_dynamic_imports(code):
    with pytest.raises(AssertionError, match="Undeclared dynamic import"):
        loader_sites("chipcompiler.data.example", ast.parse(code))


def test_guard_rejects_unregistered_package():
    with pytest.raises(AssertionError, match="Unclassified"):
        owner("chipcompiler.unknown.module")


def test_guard_rejects_wrong_module_identity():
    tree = ast.parse(
        "import sys\nfrom chipcompiler.storage.ledger import writer as implementation\n"
        "sys.modules[__name__] = implementation"
    )
    with pytest.raises(AssertionError, match="storage.ledger.results"):
        validate_facade("chipcompiler.data.step.results", tree)


def test_dispatch_cannot_replace_a_declared_handler_with_a_variable():
    tree = ast.parse(
        "import importlib\ndef run_step(step):\n"
        "    module_name = step.name\n"
        "    return importlib.import_module(module_name)"
    )
    with pytest.raises(AssertionError, match="unverified source"):
        loader_sites(KLAYOUT, tree)


@pytest.mark.parametrize(
    "code",
    [
        "import importlib as lib\ngetattr(lib, 'import_' + 'module')(target)",
        "import pkgutil\nname = 'resolve_name'\ngetattr(pkgutil, name)(target)",
        "import runpy as r\ngetattr(r, f'run_{suffix}')(target)",
        "from builtins import getattr as get\nget(__builtins__, '__im' + 'port__')(target)",
        "getattr(__builtins__, name)(target)",
        "import importlib as lib\nmodule = lib\nget = getattr\nget(module, name)(target)",
        "import pkgutil as p\nlookup = p\ngetattr(lookup, key)(target)",
    ],
)
def test_guard_rejects_computed_loader_names(code):
    with pytest.raises(AssertionError, match="Indirect dynamic loader"):
        loader_sites("chipcompiler.data.example", ast.parse(code))


def test_sealring_loader_must_receive_the_external_pdk_script():
    path = ROOT / "chipcompiler/tools/klayout_tool/chip_finish.py"
    source = path.read_text().replace(
        'step_io.pdk_file(workspace, "klayout_sealring_script")',
        'Path("chipcompiler/cli/app.py")',
    )
    with pytest.raises(AssertionError, match="unverified source"):
        loader_sites("chipcompiler.tools.klayout_tool.chip_finish", ast.parse(source))
