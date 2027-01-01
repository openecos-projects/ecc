import json
import tomllib
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data import load_workspace
from chipcompiler.data.flow.controls import project_flow_options
from chipcompiler.data.parameter import save_parameter
from chipcompiler.engine.snapshot.store import create_engineering_snapshot
from chipcompiler.storage.ledger.writer import save_ledger


def test_unchanged_legacy_geometry_batch_retains_completed_flow(
    tmp_path, minimal_ics55_pdk_factory, create_cli_project, capsys
):
    project = create_cli_project(pdk_root=minimal_ics55_pdk_factory(tmp_path / "pdk"))
    with (Path(project) / "ecc.toml").open("a") as config:
        config.write("\n[params.floorplan]\ncore_util = 0.48\n")
    assert cli_main.run(["workspace", "create", "legacy", "--project", project]) == 0
    workspace = load_workspace(Path(project) / "legacy")
    workspace.parameters.data["geometry"] = {"snapshot": False}
    assert save_parameter(workspace.parameters)
    for step in workspace.flow.steps():
        step["state"] = "Success"
    project_flow_options(workspace)
    assert save_ledger(workspace.flow)
    before = create_engineering_snapshot(workspace, workspace_id="legacy")
    params = workspace.parameters.path.read_bytes()
    completed = [step["name"] for step in workspace.flow.steps()]
    assert "pre_floorplan" in completed
    capsys.readouterr()

    scope = ["--project", project, "--workspace", "legacy", "--json"]
    batch = [*scope, "--set", "geometry.snapshot=false", "--set", "floorplan.core_util=0.48"]
    assert cli_main.run(["report", "tuning", *batch]) == 0
    preview = json.loads(capsys.readouterr().out)[0]["quality"]["parameters"]["preview"]
    assert preview["valid"]
    assert {c["key"]: (c["before"], c["after"]) for c in preview["changes"]} == {
        "geometry.mode": ("off", "off"),
        "floorplan.core_util": (0.48, 0.48),
    }
    assert preview["firstAffected"] is None
    assert preview["affected"] == preview["invalidated"] == []
    assert preview["retained"] == completed

    assert cli_main.run(["param", "apply", *batch]) == 0
    applied = json.loads(capsys.readouterr().out)[0]
    assert applied["workspace_revision"] == before["workspaceRevision"]
    assert workspace.parameters.path.read_bytes() == params
    assert json.loads(workspace.flow.path.read_text())["steps"] == before["flow"]["steps"]


@pytest.mark.parametrize("conflict", ["--set", "--unset"])
def test_project_geometry_alias_batch_is_atomic(ready_project, conflict):
    path = ready_project / "ecc.toml"
    path.write_text(
        path.read_text() + "\n[params.geometry]\nsnapshot = false\nclock_tree = false\n"
    )
    before = path.read_bytes()
    scope = ["--project", str(ready_project)]
    alias = "geometry.snapshot=true" if conflict == "--set" else "geometry.snapshot"
    assert (
        cli_main.run(["param", "apply", *scope, "--set", "geometry.mode=lazy", conflict, alias])
        == 1
    )
    assert path.read_bytes() == before
    assert cli_main.run(["param", "set", "geometry.mode", "lazy", *scope]) == 0
    assert tomllib.loads(path.read_text())["params"]["geometry"] == {
        "mode": "lazy",
        "clock_tree": False,
    }
    assert (
        cli_main.run(
            [
                "param",
                "apply",
                *scope,
                "--set",
                "geometry.snapshot=false",
                "--set",
                "geometry.mode=off",
            ]
        )
        == 0
    )
    assert tomllib.loads(path.read_text())["params"]["geometry"] == {
        "mode": "off",
        "clock_tree": False,
    }
    assert cli_main.run(["param", "unset", "geometry.snapshot", *scope]) == 0
    assert tomllib.loads(path.read_text())["params"]["geometry"] == {"clock_tree": False}


def test_project_parameter_apply_is_atomic(ready_project):
    project = ready_project

    rc = cli_main.run(
        [
            "param",
            "apply",
            "--project",
            str(project),
            "--set",
            "design.frequency_mhz=250",
            "--set",
            "floorplan.core_util=0.65",
        ]
    )

    assert rc == 0
    text = (project / "ecc.toml").read_text(encoding="utf-8")
    assert "frequency_mhz = 250.0" in text
    assert "core_util = 0.65" in text


def test_parameter_apply_rejects_conflicting_batch_without_writes(ready_project):
    project = ready_project
    before = (project / "ecc.toml").read_bytes()

    rc = cli_main.run(
        [
            "param",
            "apply",
            "--project",
            str(project),
            "--set",
            "placement:place.target_density=0.65",
            "--unset",
            "placement:place.target_density",
        ]
    )

    assert rc == 1
    assert (project / "ecc.toml").read_bytes() == before
