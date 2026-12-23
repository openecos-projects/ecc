"""Executable constraints for the single-owner hardcode rules.

The guard scans first-party sources (``chipcompiler/``, excluding
``thirdparty/``) for four regressions:

* a frozen ``<step>_<tool>`` directory literal outside its owner table,
* a builder-owned artifact file name outside its owning builder or a listed
  consumer,
* an authoritative ledger write outside the storage writer,
* a direct ``.tool == "<literal>"`` comparison instead of ``ToolName``.

Every allowlist entry names its reason. The ceiling below is the set that
existed when the guard shipped; entries may be removed as consumers migrate but
the guard fails if one is added.
"""

import ast
from pathlib import Path

import chipcompiler
from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.data.types import SkippableStepEnum, ToolName

_PACKAGE_ROOT = Path(chipcompiler.__file__).resolve().parent

_STEP_DIRECTORY_LITERALS = frozenset(
    {
        *STEP_DIRECTORIES.values(),
        f"{SkippableStepEnum.TIMING_OPT.value}_{ToolName.SIZER.value}",
    }
)

_ARTIFACT_OWNERS = {
    "qor_summary.json": {"tools/ecc/builder.py", "tools/yosys/builder.py"},
    "qor_metrics.json": {"tools/ecc/builder.py", "tools/yosys/builder.py"},
    "qor_hotspots.json": {"tools/ecc/builder.py", "tools/yosys/builder.py"},
    "sta_timing_issues.json": {"tools/ecc/builder.py"},
    "geometry.manifest": {"data/artifacts/names.py"},
    "subflow.json": {
        "tools/ecc/builder.py",
        "tools/yosys/builder.py",
        "tools/kepler_formal/builder.py",
    },
    "checklist.json": {
        "data/checklist.py",
        "tools/ecc/builder.py",
        "tools/yosys/builder.py",
        "tools/kepler_formal/builder.py",
    },
    "run_lec_status.rpt": {"tools/kepler_formal/builder.py"},
    "equiv_status.rpt": {"tools/kepler_formal/builder.py"},
}

_ARTIFACT_NAMES = frozenset(_ARTIFACT_OWNERS)

_TOOL_NAMES = frozenset(member.value for member in ToolName)

# Directory literals: the table in data/step/directories.py owns them; the design-report
# display table is a contract vocabulary, not directory resolution.
_STEP_DIR_ALLOWLIST = {
    "engine/signoff/report_data.py": "design-report display-name canonicalization table",
}

# Artifact names: tools/*/builder.py produce them. Consumers that read the
# files without a WorkspaceStep are listed with their reason.
_ARTIFACT_ALLOWLIST = {
    "cli/inspection/step_view.py": "CLI reads per-step analysis/checklist artifacts for display",
    "cli/inspection/project_checkers.py": "CLI reads checker QoR metrics",
    "cli/command_handlers/signoff_check.py": "CLI reads the workspace checklist",
    "cli/experiments/operations.py": "experiment records read exported checklists",
    "engine/signoff/report_extract.py": "design-report extraction reads analysis/report artifacts",
    "engine/signoff/report_checklist.py": "design-report renders the workspace checklist",
    "engine/signoff/analysis.py": "signoff analysis reads QoR summaries",
    "engine/signoff/collector.py": "signoff collector packages LEC/QoR artifacts",
    "engine/snapshot/projections.py": (
        "snapshot artifact index reads builder-owned leaves without steps"
    ),
    "analysis/qor/loader.py": "QoR loader reads the analysis directory",
    "tools/ecc/signoff_checklist.py": "ECC checklist aggregates its analysis artifacts",
    "tools/ecc/sta_artifacts.py": "STA artifact publication names its own outputs",
    "tools/ecc/sta_qor.py": "STA QoR reader names its own summary",
    "tools/ecc/metrics.py": "ECC metrics reader names its own analysis files",
}

# Normal saves and the two raw recovery paths share this one owner.
_FLOW_WRITE_OWNERS = {
    "storage/ledger/writer.py": "ledger transactions and recovery writes",
}


def _tool_attribute(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "tool"


class _LedgerWrites(ast.NodeVisitor):
    """Follow json_write and destination aliases within each lexical scope."""

    def __init__(self) -> None:
        self.writers = {"json_write"}
        self.paths: set[str] = set()
        self.lines: list[int] = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        writers, paths = self.writers, self.paths
        self.writers, self.paths = writers.copy(), paths.copy()
        self.generic_visit(node)
        self.writers, self.paths = writers, paths

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for item in node.names:
            if item.name == "json_write":
                self.writers.add(item.asname or item.name)
            elif item.asname:
                self.writers.discard(item.asname)

    def _writer(self, expr: ast.expr) -> bool:
        return (isinstance(expr, ast.Name) and expr.id in self.writers) or (
            isinstance(expr, ast.Attribute) and expr.attr == "json_write"
        )

    def _ledger_path(self, expr: ast.expr) -> bool:
        for child in ast.walk(expr):
            if isinstance(child, ast.Name) and child.id in self.paths:
                return True
            if (
                isinstance(child, ast.Constant)
                and isinstance(child.value, str)
                and child.value.rsplit("/", 1)[-1] == "flow.json"
            ):
                return True
            if isinstance(child, ast.Attribute) and child.attr == "path":
                target = child.value
                if isinstance(target, ast.Attribute) and target.attr == "flow":
                    return True
                if isinstance(target, ast.Name) and target.id == "flow":
                    return True
        return False

    def visit_Assign(self, node: ast.Assign | ast.AnnAssign) -> None:
        if node.value is None:
            return
        self.visit(node.value)
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(target, ast.Name):
                if self._writer(node.value):
                    self.writers.add(target.id)
                if self._ledger_path(node.value):
                    self.paths.add(target.id)
                else:
                    self.paths.discard(target.id)

    visit_AnnAssign = visit_Assign

    def visit_Call(self, node: ast.Call) -> None:
        if self._writer(node.func):
            destinations = node.args[:1] + [
                kw.value for kw in node.keywords if kw.arg in {"file_path", "path"}
            ]
            if any(self._ledger_path(dest) for dest in destinations):
                self.lines.append(node.lineno)
        self.generic_visit(node)


def _tool_literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value if node.value in _TOOL_NAMES else None
    return None


def scan(root: Path) -> list[tuple[str, int, str, str]]:
    """Return ``(module, line, rule, literal)`` violations under *root*."""
    violations: list[tuple[str, int, str, str]] = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if relative.startswith("thirdparty/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if relative not in _FLOW_WRITE_OWNERS:
            writes = _LedgerWrites()
            writes.visit(tree)
            for line in writes.lines:
                violations.append((relative, line, "ledger-write", "flow.json"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value
                if relative not in {"data/step/directories.py", *_STEP_DIR_ALLOWLIST}:
                    for name in _STEP_DIRECTORY_LITERALS:
                        if value == name or value.startswith(f"{name}/"):
                            violations.append((relative, node.lineno, "step-directory", value))
                            break
                if (
                    value in _ARTIFACT_NAMES
                    and relative not in _ARTIFACT_OWNERS[value]
                    and relative not in _ARTIFACT_ALLOWLIST
                ):
                    violations.append((relative, node.lineno, "artifact-name", value))
            if isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
                for left, right in zip(operands[:-1], operands[1:], strict=True):
                    literal = _tool_literal(right if _tool_attribute(left) else left)
                    if literal is not None and (_tool_attribute(left) or _tool_attribute(right)):
                        violations.append((relative, node.lineno, "tool-comparison", literal))
    return violations


def _write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def test_first_party_sources_follow_the_guard():
    assert scan(_PACKAGE_ROOT) == []


def test_guard_rejects_a_directory_literal_outside_the_owner(tmp_path):
    _write(tmp_path, "engine/consumer.py", 'DIR = "harden_ecc"\n')

    assert scan(tmp_path) == [("engine/consumer.py", 1, "step-directory", "harden_ecc")]


def test_guard_accepts_the_same_literal_in_the_owner_table(tmp_path):
    _write(tmp_path, "data/step/directories.py", 'DIR = "harden_ecc"\n')

    assert scan(tmp_path) == []


def test_guard_rejects_an_artifact_name_outside_its_owner(tmp_path):
    _write(tmp_path, "engine/consumer.py", 'NAME = "qor_hotspots.json"\n')
    _write(tmp_path, "engine/other.py", 'NAME = "qor_summary.json"\n')
    _write(tmp_path, "tools/ecc/builder.py", 'NAME = "qor_hotspots.json"\n')
    _write(tmp_path, "tools/kepler_formal/builder.py", 'NAME = "qor_hotspots.json"\n')

    assert scan(tmp_path) == [
        ("engine/consumer.py", 1, "artifact-name", "qor_hotspots.json"),
        ("engine/other.py", 1, "artifact-name", "qor_summary.json"),
        ("tools/kepler_formal/builder.py", 1, "artifact-name", "qor_hotspots.json"),
    ]


def test_geometry_manifest_name_has_one_owner(tmp_path):
    for module in (
        "data/artifacts/names.py",
        "tools/ecc/builder.py",
        "cli/command_handlers/chipview.py",
    ):
        _write(tmp_path, module, 'NAME = "geometry.manifest"\n')

    assert scan(tmp_path) == [
        ("cli/command_handlers/chipview.py", 1, "artifact-name", "geometry.manifest"),
        ("tools/ecc/builder.py", 1, "artifact-name", "geometry.manifest"),
    ]


def test_guard_rejects_a_direct_ledger_write_outside_the_owners(tmp_path):
    _write(
        tmp_path,
        "tools/example/module.py",
        "from chipcompiler.utility import json_write\n"
        "def reset(workspace):\n"
        "    json_write(workspace.flow.path, workspace.flow.data)\n",
    )
    _write(
        tmp_path,
        "storage/ledger/writer.py",
        "from chipcompiler.utility import json_write\n"
        'json_write(workspace_dir / "home" / "flow.json", data)\n',
    )

    assert scan(tmp_path) == [("tools/example/module.py", 3, "ledger-write", "flow.json")]


def test_guard_follows_writer_and_flow_path_aliases(tmp_path):
    _write(
        tmp_path,
        "engine/reconcile.py",
        "from chipcompiler.utility import json_write as persist\n"
        "def recover(root):\n"
        '    path: Path = root / "home" / "flow.json"\n'
        "    persist(file_path=path, data={})\n"
        "def report(path):\n"
        "    persist(path, {})\n"
        "def save(workspace):\n"
        "    destination = workspace.flow.path\n"
        "    publish = utility.json_write\n"
        "    publish(destination, {})\n",
    )
    assert scan(tmp_path) == [
        ("engine/reconcile.py", 4, "ledger-write", "flow.json"),
        ("engine/reconcile.py", 10, "ledger-write", "flow.json"),
    ]


def test_guard_rejects_a_tool_attribute_compared_with_a_string(tmp_path):
    _write(tmp_path, "engine/consumer.py", 'if step.tool == "ecc":\n    pass\n')

    assert scan(tmp_path) == [("engine/consumer.py", 1, "tool-comparison", "ecc")]


def test_guard_ignores_a_payload_that_mentions_the_ledger(tmp_path):
    _write(
        tmp_path,
        "engine/consumer.py",
        "from chipcompiler.utility import json_write\n"
        'json_write(report_path, {"source": "flow.json"})\n',
    )

    assert scan(tmp_path) == []


def test_guard_ignores_unrelated_strings(tmp_path):
    _write(
        tmp_path,
        "engine/consumer.py",
        'logger.info("output written to %s", path)\nNAME = "spindle"\n',
    )

    assert scan(tmp_path) == []


def test_guard_excludes_thirdparty(tmp_path):
    _write(tmp_path, "thirdparty/vendor.py", 'DIR = "harden_ecc"\nNAME = "subflow.json"\n')

    assert scan(tmp_path) == []


# Rule membership is part of the contract: an entry may move out of a list,
# never into a different rule's list.
_STEP_DIR_ALLOWLIST_CEILING = frozenset({"engine/signoff/report_data.py"})
_ARTIFACT_ALLOWLIST_CEILING = frozenset(
    {
        "cli/inspection/step_view.py",
        "cli/inspection/project_checkers.py",
        "cli/command_handlers/signoff_check.py",
        "cli/experiments/operations.py",
        "engine/signoff/report_extract.py",
        "engine/signoff/report_checklist.py",
        "engine/signoff/analysis.py",
        "engine/signoff/collector.py",
        "engine/snapshot/projections.py",
        "analysis/qor/loader.py",
        "tools/ecc/signoff_checklist.py",
        "tools/ecc/sta_artifacts.py",
        "tools/ecc/sta_qor.py",
        "tools/ecc/metrics.py",
    }
)
_FLOW_WRITE_OWNERS_CEILING = frozenset({"storage/ledger/writer.py"})


def test_allowlists_only_shrink_from_the_shipped_ceilings():
    assert set(_STEP_DIR_ALLOWLIST) <= _STEP_DIR_ALLOWLIST_CEILING
    assert set(_ARTIFACT_ALLOWLIST) <= _ARTIFACT_ALLOWLIST_CEILING
    assert set(_FLOW_WRITE_OWNERS) <= _FLOW_WRITE_OWNERS_CEILING
    assert all(reason for reason in _STEP_DIR_ALLOWLIST.values())
    assert all(reason for reason in _ARTIFACT_ALLOWLIST.values())
    assert all(reason for reason in _FLOW_WRITE_OWNERS.values())
