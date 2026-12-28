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
        },
    )
    assert save_parameter(workspace.parameters)
    (directory / "home" / "flow.json").write_text(
        json.dumps(
            current_flow_document(
                [
                    {"name": "synthesis", "tool": "yosys", "state": "Unstart"},
                    {"name": "placement", "tool": "placeopt", "state": "Unstart"},
                    {"name": "cts", "tool": "placeopt", "state": "Unstart"},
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


def test_config_reads_current_placement_values(project_workspace, capsys):
    project, _workspace = project_workspace

    rc, records = _inspect(project, capsys)

    assert rc == 0
    assert {
        (row["key"], row["value"], row["source"])
        for row in records
        if row.get("scope") == "workspace"
        and row.get("key")
        in {"placement:place.target_density", "placement:place.timing_sizing_action"}
    } == {
        ("placement:place.timing_sizing_action", "up", "workspace"),
        ("placement:place.target_density", 0.65, "workspace"),
        ("placement:place.target_density", 0.55, "cli (create-time)"),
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
    workspace.config["placeopt"].write_text("{broken")

    rc, records = _inspect(project, capsys)

    assert rc == 1
    assert [record["error"] for record in records] == ["invalid_config"]
    assert records[0]["reason"].startswith("unreadable workspace parameters:")


def test_emitted_project_and_workspace_inspect_commands_work_from_nested_workspace(
    project_workspace, tmp_path, minimal_ics55_pdk_factory, monkeypatch, capsys
):
    import shlex

    project, workspace = project_workspace
    workspace.parameters.data["pdk_root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    assert save_parameter(workspace.parameters)
    nested = workspace.directory / "log"
    nested.mkdir(exist_ok=True)
    monkeypatch.chdir(nested)

    rc = cli_main.run(["config", "--json"])
    assert rc == 0
    records = json.loads(capsys.readouterr().out)
    rows = {
        (row["scope"], row["source"]): row["inspect"]
        for row in records
        if row.get("key") == "design.frequency_mhz"
    }

    project_argv = shlex.split(rows[("project", "ecc.toml")])[1:] + ["--json"]
    assert cli_main.run(project_argv) == 0
    project_shown = json.loads(capsys.readouterr().out)[0]
    assert (project_shown["value"], project_shown["source"]) == (100.0, "ecc.toml")

    workspace_argv = shlex.split(rows[("workspace", "workspace")])[1:] + ["--json"]
    assert cli_main.run(workspace_argv) == 0
    workspace_shown = json.loads(capsys.readouterr().out)[0]
    assert (workspace_shown["value"], workspace_shown["source"]) == (600.0, "workspace")
