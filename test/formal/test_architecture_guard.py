"""Keep every first-party import on the six-layer DAG, including lazy and typed imports."""

import ast
import os
import subprocess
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


def _commit_available(rev: str) -> bool:
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{rev}^{{commit}}"],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def changed_python_files() -> set[Path]:
    def paths(*args: str) -> set[Path]:
        output = subprocess.check_output(["git", *args, "-z", "--", "*.py"], cwd=ROOT)
        return {ROOT / os.fsdecode(p) for p in output.split(b"\0") if p}

    files = paths("ls-files", "--others", "--exclude-standard")
    for base in ("14c0f53f", "HEAD"):
        if _commit_available(base):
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


@pytest.mark.parametrize(
    "module_name",
    [
        "chipcompiler.project.inputs.timing",
        "chipcompiler.cli.project.timing_inputs",
        "chipcompiler.project.config",
    ],
)
def test_timing_and_project_config_cold_import_cleanly(module_name: str):
    import sys

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run(
        [sys.executable, "-B", "-c", f"import {module_name}"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Cold import failed for {module_name}:\n{proc.stderr}"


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
