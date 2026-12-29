"""Shared fixtures for CLI command tests."""

import json
import os
import shutil
from types import SimpleNamespace
from typing import Any

import pytest


@pytest.fixture
def forbid_step_rebuild(monkeypatch):
    """Use real ledger loading and resume checks while guarding a completed run."""

    def unexpected(*args, **kwargs):
        pytest.fail("no-op run must not rebuild step workspaces")

    monkeypatch.setattr("chipcompiler.engine.EngineFlow.create_step_workspaces", unexpected)


class DummyFlow:
    has_init_value = False
    run_steps_value = True
    instances = []

    def __init__(self, workspace):
        self.workspace = workspace
        self.added_steps = []
        self.create_called = False
        self.run_called = False
        self.workspace_steps = []
        DummyFlow.instances.append(self)

    def has_init(self):
        return self.has_init_value

    def add_step(self, step, tool, state):
        self.added_steps.append((step, tool, state))

    def load(self):
        return True

    def create_step_workspaces(self, **_kwargs):
        self.create_called = True

    def run_steps(self, **_kwargs):
        self.run_called = True
        return self.run_steps_value

    def run_step(self, workspace_step):
        from chipcompiler.data import StateEnum

        self.run_called = True
        return StateEnum.Success if self.run_steps_value else StateEnum.Imcomplete


@pytest.fixture
def flow_mocks(monkeypatch):
    """Install create_workspace/EngineFlow mocks for `ecc run` tests.

    Returns a namespace with `capture` (the create_workspace kwargs and the
    flow options projections requested for the stub workspace) and `flow`
    (the DummyFlow class, for instance/state assertions).
    """
    from chipcompiler.data.flow import options as flow_options

    capture: dict[str, Any] = {"create_kwargs": None, "options_projections": []}
    workspace_obj = SimpleNamespace(
        name="workspace", flow=SimpleNamespace(data={"schema_version": 3, "steps": []})
    )
    project_flow_options = flow_options.sync_flow_options_projection

    def fake_flow_options_projection(workspace, *, persist=False):
        # The stub workspace has no ledger on disk to project into; record the
        # request. Real workspaces built by a test keep the real projection.
        if workspace is not workspace_obj:
            return project_flow_options(workspace, persist=persist)
        capture["options_projections"].append({"persist": persist})
        return False

    monkeypatch.setattr(flow_options, "sync_flow_options_projection", fake_flow_options_projection)

    DummyFlow.instances = []
    DummyFlow.has_init_value = False
    DummyFlow.run_steps_value = True

    def fake_create_workspace(**kwargs):
        capture["create_kwargs"] = kwargs
        return workspace_obj

    monkeypatch.setattr("chipcompiler.storage.workspace.create_workspace", fake_create_workspace)
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", DummyFlow)
    monkeypatch.setattr(
        "chipcompiler.rtl2gds.builder.build_rtl2gds_flow",
        lambda *, skip=(), lec_engine=None, **_: [("synthesis", "yosys", "Unstart")],
    )
    monkeypatch.setattr(
        "chipcompiler.cli.project.config._validate_pdk_contents",
        lambda name, root, overrides=None: None,
    )

    return SimpleNamespace(capture=capture, flow=DummyFlow)


@pytest.fixture
def manifest_stubs(capsys, plain_records):
    """Shared manifest-project scaffolding: project.json writer, workspace
    entry builder, and record reader bound to capsys."""

    def _write(project_dir, workspaces, **overrides):
        rtl = project_dir / "rtl" / "gcd.v"
        rtl.parent.mkdir(parents=True, exist_ok=True)
        rtl.write_text("module gcd(input clk); endmodule\n")
        (project_dir / "pdk").mkdir(exist_ok=True)
        ((project_dir / "pdk") / "VERSION").write_text("ics55-v2\n")
        document = {
            "schema_version": 1,
            "design_name": "gcd",
            "root_path": str(project_dir),
            "base_design": {
                "pdk": "ics55",
                "pdk_root": str(project_dir / "pdk"),
                "top_module": "gcd",
                "clock": "clk",
                "rtl_list": ["rtl/gcd.v"],
                "frequency_mhz": 100,
            },
            "workspaces": workspaces,
        }
        document.update(overrides)
        (project_dir / "project.json").write_text(json.dumps(document))

    def _entry(project_dir, workspace_id, status="success"):
        return {
            "workspace_id": workspace_id,
            "workspace_path": str(project_dir / workspace_id),
            "status": status,
        }

    def _records():
        return plain_records(capsys.readouterr().out)

    return SimpleNamespace(write=_write, entry=_entry, records=_records)


@pytest.fixture
def write_workspace_qor():
    """Save a rated report matching the supplied ledger before any test corruption."""
    from chipcompiler.analysis.qor import build_qor_analysis
    from chipcompiler.analysis.qor.schema import validate_report

    def write(root, flow, score, *, profile="balanced"):
        workspace = SimpleNamespace(
            directory=root,
            flow=SimpleNamespace(data=flow),
            parameters=SimpleNamespace(data={"design": "gcd"}),
            design=SimpleNamespace(name="gcd"),
        )
        report = build_qor_analysis(workspace).to_dict()
        report["scalar_summary"].update(
            score=score,
            status="NOT_RATED" if score is None else "FAIL" if score == 0 else "GREEN",
            profile=profile,
        )
        assert validate_report(report) == []
        (root / "home" / "qor_report.json").write_text(json.dumps(report))
        return report

    return write


@pytest.fixture
def spy_mutations(monkeypatch):
    """Factory installing chmod/rmtree spies AT CALL TIME.

    Overwrite-guard tests call it after their own setup chmods, so only
    the command-under-test's mutations are recorded."""

    def _install():
        calls = {"chmod": [], "rmtree": []}
        real_chmod = os.chmod
        real_rmtree = shutil.rmtree

        def chmod_spy(path, mode, **kwargs):
            calls["chmod"].append(path)
            return real_chmod(path, mode, **kwargs)

        def rmtree_spy(path, *args, **kwargs):
            calls["rmtree"].append(path)
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(os, "chmod", chmod_spy)
        monkeypatch.setattr(shutil, "rmtree", rmtree_spy)
        return calls

    return _install


@pytest.fixture
def set_flow_preset():
    """Set [flow] preset in a project's ecc.toml."""

    def _set(project_dir, preset):
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            content = f.read()
        content = content.replace('preset = "rtl2gds"', f'preset = "{preset}"')
        with open(toml_path, "w") as f:
            f.write(content)

    return _set


@pytest.fixture
def patch_all_flow_builders():
    """Patch every preset builder with a distinctive two-step stub chain.

    The marker steps are registered steps without required design data, so
    the capability check of a declared skip policy accepts every stub chain.
    """

    def _patch(monkeypatch):
        markers = {}
        for attr, marker in (
            ("build_rtl2gds_flow", "gds"),
            ("build_syn_sta_flow", "signoff"),
            ("build_synthesis_lec_flow", "abstract_lef"),
        ):
            steps = [("synthesis", "yosys", "Unstart"), (marker, "ecc", "Unstart")]
            markers[attr] = steps
            monkeypatch.setattr(f"chipcompiler.rtl2gds.builder.{attr}", lambda steps=steps: steps)
        return markers

    return _patch


@pytest.fixture
def fresh_project(tmp_path, monkeypatch, minimal_ics55_pdk_factory):
    """A project whose fresh runs build a real workspace and a real ledger."""
    from chipcompiler.cli import main as cli_main
    from chipcompiler.engine import EngineFlow

    class _LedgerOnlyFlow(EngineFlow):
        """The real flow ledger, without step workspaces or tool execution."""

        def create_step_workspaces(self, **_kwargs):
            self.workspace_steps = list(self.workspace.flow.data.get("steps", []))

        def run_steps(self, **_kwargs):
            return True

    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _LedgerOnlyFlow)
    monkeypatch.setattr(
        "chipcompiler.rtl2gds.builder.build_rtl2gds_flow",
        lambda *, skip=(), lec_engine=None, **_: [
            ("synthesis", "yosys", "Unstart"),
            ("pre_floorplan", "ecc", "Unstart"),
            ("placement", "dreamplace", "Unstart"),
        ],
    )
    monkeypatch.setattr(
        "chipcompiler.cli.project.config._validate_pdk_contents",
        lambda name, root, overrides=None: None,
    )
    project = tmp_path / "project"
    assert cli_main.run(["init", str(project), "--design-name", "gcd"]) == 0
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    (project / "gcd.v").write_text("module gcd(input clk); endmodule\n")
    assert cli_main.run(["project", "set", "design.rtl", "gcd.v", "--project", str(project)]) == 0
    config = project / "ecc.toml"
    config.write_text(config.read_text().replace('root = ""', f'root = "{pdk}"'))
    return project
