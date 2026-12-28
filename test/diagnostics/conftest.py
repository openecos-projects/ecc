import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chipcompiler.cli.app import app
from chipcompiler.cli.inspection.env_probe import PASS, ProbeResult
from chipcompiler.engine import create_workspace_from_spec
from chipcompiler.project import mutate_project_manifest
from test.cli.conftest import create_cli_project
from test.flow_fixture import step_fields


@pytest.fixture
def project(tmp_path, minimal_ics55_pdk_factory, monkeypatch):
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    project = Path(create_cli_project(tmp_path, pdk_root=pdk))
    fixture = Path(__file__).parents[1] / "fixtures/workspace_spec/valid.json"
    spec = json.loads(fixture.read_text())
    create_workspace_from_spec(
        project / "source",
        spec["workspaceSpec"],
        {"inputs": {"rtl-main": str(project / "rtl/gcd.v")}, "pdk": {"root": str(pdk)}},
    )
    (project / "project.json").write_text(
        json.dumps(
            {"schema_version": 1, "design_name": "gcd", "root_path": str(project), "workspaces": []}
        )
    )
    mutate_project_manifest(
        project,
        {
            "type": "register_workspace",
            "workspace_id": "source",
            "workspace_path": str(project / "source"),
        },
    )
    monkeypatch.setattr(
        "chipcompiler.cli.inspection.env_probe.static_probe",
        lambda component: ProbeResult(component, PASS),
    )
    return project


@pytest.fixture
def inspect_project(project):
    def snapshot():
        return {
            p.relative_to(project): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in project.rglob("*")
        }

    def invoke(*args):
        before = snapshot()
        result = CliRunner().invoke(
            app, [*args, "--project", str(project), "--json"], catch_exceptions=False
        )
        assert snapshot() == before
        return result.exit_code, json.loads(result.stdout)

    return invoke


@pytest.fixture
def set_flow(project):
    path = project / "source/home/flow.json"
    original = json.loads(path.read_text())

    steps = {step["name"]: step for step in original["steps"]}
    # Historical diagnosis bundles can still contain the former Sizer stages.
    for name in ("preplace", "timing_optimization"):
        steps[name] = {
            "name": name,
            "tool": "sizer",
            "state": "Unstart",
            **step_fields(name, "sizer"),
        }

    def update(names, **overrides):
        records = [{**steps[name], **overrides.get(name, {})} for name in names]
        path.write_text(json.dumps({**original, "steps": records}))

    return update
