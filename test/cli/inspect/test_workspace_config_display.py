"""Configuration inspection reads workspace values, not creation-time overrides."""

import json
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data import save_parameter
from chipcompiler.data.parameter import get_parameters
from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace import Workspace, build_workspace_config_paths
from chipcompiler.data.workspace.tool_configs import write_missing_tool_configs
from test.cli.params.test_workspace_commands import _write_manifest
from test.flow_fixture import current_flow_document


@pytest.fixture
def project_workspace(create_cli_project, mock_pdk_validation):
    mock_pdk_validation()
    project = Path(create_cli_project())
    _write_manifest(str(project))
    directory = project / "baseline"
    (directory / "home").mkdir(parents=True)
    workspace = Workspace(directory=directory)
    workspace.pdk = PDK(name="ics55", version="v2")
    workspace.config = build_workspace_config_paths(workspace)
    write_missing_tool_configs(workspace)
    workspace.parameters = get_parameters("ics55", directory / "home" / "params.toml")
    workspace.parameters.data.update(
        design="gcd",
        top_module="gcd",
        clock="clk",
        frequency_max=600.0,
        step_params={
            "placement": {"place.target_density": 0.65, "place.timing_sizing_action": "up"},
            "diff_opt": {"place.timing_sizing_action": "down"},
        },
    )
    assert save_parameter(workspace.parameters)
    (directory / "home" / "flow.json").write_text(
        json.dumps(
            current_flow_document(
                [
                    {"name": "synthesis", "tool": "yosys", "state": "Unstart"},
                    {"name": "placement", "tool": "dreamplace", "state": "Unstart"},
                    {"name": "diff_opt", "tool": "dreamplace", "state": "Unstart"},
                ]
            )
        )
    )
    (directory / "home" / "cli-param-overrides.json").write_text(
        json.dumps(
            {
                "design.frequency_mhz": 500.0,
                "placement:place.target_density": 0.55,
            }
        )
    )
    return project, workspace


def _inspect(project, capsys):
    rc = cli_main.run(["config", "--project", str(project), "--workspace", "baseline", "--json"])
    return rc, json.loads(capsys.readouterr().out)


def test_config_keeps_project_current_workspace_and_create_time_values_distinct(
    project_workspace, capsys
):
    project, workspace = project_workspace
    files = [project / "project.json", workspace.parameters.path]
    before = {path: path.read_bytes() for path in files}

    rc, records = _inspect(project, capsys)

    assert rc == 0
    assert {
        (row["scope"], row["value"], row["source"], row["inspect"])
        for row in records
        if row.get("key") == "design.frequency_mhz"
    } == {
        ("project", 100.0, "ecc.toml", f"ecc param show design.frequency_mhz --project {project}"),
        (
            "workspace",
            600.0,
            "workspace",
            f"ecc param show design.frequency_mhz --project {project} --workspace baseline",
        ),
        (
            "workspace",
            500.0,
            "cli (create-time)",
            f"ecc param show design.frequency_mhz --project {project} --workspace baseline",
        ),
    }
    assert {path: path.read_bytes() for path in files} == before


def test_config_reads_each_steps_current_value(project_workspace, capsys):
    project, _workspace = project_workspace

    rc, records = _inspect(project, capsys)

    assert rc == 0
    assert {
        (row["key"], row["value"], row["source"])
        for row in records
        if row.get("scope") == "workspace"
        and row.get("key", "").endswith(":place.timing_sizing_action")
    } == {
        ("placement:place.timing_sizing_action", "up", "workspace"),
        ("diff_opt:place.timing_sizing_action", "down", "workspace"),
    }


def test_config_does_not_relabel_unchanged_provenance_as_another_value(project_workspace, capsys):
    project, workspace = project_workspace
    workspace.parameters.data["frequency_max"] = 500.0
    assert save_parameter(workspace.parameters)

    rc, records = _inspect(project, capsys)

    assert rc == 0
    assert {
        (row["value"], row["source"])
        for row in records
        if row.get("key") == "design.frequency_mhz" and row["scope"] == "workspace"
    } == {(500.0, "workspace")}


def test_config_reports_unreadable_workspace_config(project_workspace, capsys):
    project, workspace = project_workspace
    workspace.config["dreamplace"].write_text("{broken")

    rc, records = _inspect(project, capsys)

    assert rc == 1
    assert [record["error"] for record in records] == ["invalid_config"]
    assert records[0]["reason"].startswith("unreadable workspace parameters:")
