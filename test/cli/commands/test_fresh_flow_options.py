"""A freshly built ledger carries the options projection (#424).

`EngineFlow.add_step` saves the ledger with its steps only. The fresh-run
path therefore writes the options projection once the ledger is complete;
otherwise the first workspace load, even from a query, rewrites flow.json.
"""

import json

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data import load_workspace
from chipcompiler.data.flow.options import geometry_snapshot_requested


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["run", "--workspace", "fresh"], id="run"),
        pytest.param(["workspace", "create", "fresh"], id="workspace-create"),
    ],
)
def test_fresh_workspace_ledger_carries_the_options_projection(fresh_project, command):
    assert cli_main.run([*command, "--project", str(fresh_project)]) == 0

    # Read the file as the command left it: nothing has loaded the workspace yet.
    flow_json = fresh_project / "fresh" / "home" / "flow.json"
    persisted = flow_json.read_bytes()
    assert json.loads(persisted)["options"] == {
        "geometry": {"mode": "eager", "snapshot": True, "clock_tree": True},
        "replay": {"enabled": True},
    }

    assert load_workspace(fresh_project / "fresh") is not None
    assert flow_json.read_bytes() == persisted


def test_fresh_run_requests_one_persisted_projection(create_cli_project, flow_mocks):
    assert cli_main.run(["run", "--project", create_cli_project()]) == 0

    assert flow_mocks.capture["options_projections"] == [{"persist": True}]


@pytest.mark.parametrize("scope", ["project", "run"])
def test_snapshot_override_reaches_loaded_workspace(fresh_project, scope):
    command = ["run", "--workspace", "fast", "--project", str(fresh_project)]
    if scope == "project":
        assert (
            cli_main.run(
                ["param", "set", "geometry.snapshot", "false", "--project", str(fresh_project)]
            )
            == 0
        )
    else:
        command.extend(["--set", "geometry.snapshot=false"])
    assert cli_main.run(command) == 0

    workspace = load_workspace(fresh_project / "fast")
    assert workspace is not None
    assert geometry_snapshot_requested(workspace) is False
    assert json.loads((fresh_project / "fast/home/flow.json").read_text())["options"] == {
        "geometry": {"mode": "off", "snapshot": False, "clock_tree": False},
        "replay": {"enabled": False},
    }


@pytest.mark.parametrize(
    "project,override,mode",
    [
        ("snapshot = false", "geometry.mode=lazy", "lazy"),
        ('mode = "lazy"', "geometry.snapshot=false", "off"),
    ],
)
def test_fresh_alias_precedence_and_workspace_restore(fresh_project, project, override, mode):
    from chipcompiler.params import workspace_param_diff

    config = fresh_project / "ecc.toml"
    config.write_text(config.read_text() + f"\n[params.geometry]\n{project}\n")
    scope = ["--workspace", "fast", "--project", str(fresh_project)]
    assert cli_main.run(["run", *scope, "--set", override]) == 0
    path = fresh_project / "fast"
    workspace = load_workspace(path)
    assert workspace.parameters.data["geometry"] == {"mode": mode}
    assert json.loads((path / "home/cli-param-overrides.json").read_text()) == {
        "geometry.mode": mode
    }
    sources = workspace.parameters.data["_param_sources"]
    assert {k: v for k, v in sources.items() if k.startswith("geometry.")} == {
        "geometry.mode": "cli"
    }
    assert cli_main.run(["param", "set", "geometry.snapshot", "true", *scope]) == 0
    assert workspace_param_diff(load_workspace(path)) == [
        {"key": "geometry.mode", "baseline": mode, "value": "eager"}
    ]
    assert cli_main.run(["param", "unset", "geometry.snapshot", *scope]) == 0
    restored = load_workspace(path)
    assert restored.parameters.data["geometry"] == {"mode": mode}
    assert not workspace_param_diff(restored)


@pytest.mark.parametrize("enabled", [False, True])
def test_workspace_cli_execution_persists_only_in_ledger(
    fresh_project, enabled, monkeypatch, capsys
):
    monkeypatch.delenv("ECC_STEP_SUBPROCESS", raising=False)
    config = fresh_project / "ecc.toml"
    before_config = config.read_bytes()
    flag = "--step-subprocess" if enabled else "--no-step-subprocess"
    assert (
        cli_main.run(["workspace", "create", "fresh", "--project", str(fresh_project), flag]) == 0
    )
    workspace = fresh_project / "fresh"
    flow_path = workspace / "home" / "flow.json"
    assert json.loads(flow_path.read_bytes())["options"]["execution"] == {
        "step_subprocess": enabled
    }
    params = workspace / "home" / "params.toml"
    before_params = params.read_bytes()
    assert b"step_subprocess" not in before_params
    capsys.readouterr()
    command = ["workspace", "execution", "fresh", "--project", str(fresh_project), "--plain"]
    assert cli_main.run(command) == 0
    output = capsys.readouterr().out
    assert f"step_subprocess={json.dumps(enabled)}" in output.split()
    assert "source=home/flow.json" in output
    opposite = "--no-step-subprocess" if enabled else "--step-subprocess"
    assert (
        cli_main.run(
            [*command, opposite, "--expected-revision", "1", "--command-id", "execution-1"]
        )
        == 0
    )
    before_retry = flow_path.read_bytes()
    assert cli_main.run([*command, flag, "--expected-revision", "1"]) == 21
    conflict = capsys.readouterr()
    assert "actualWorkspaceRevision=2" in conflict.out + conflict.err
    assert "expectedWorkspaceRevision=1" in conflict.out + conflict.err
    assert (
        cli_main.run(
            [*command, opposite, "--expected-revision", "1", "--command-id", "execution-1"]
        )
        == 0
    )
    assert flow_path.read_bytes() == before_retry
    assert json.loads(before_retry)["options"]["execution"] == {"step_subprocess": not enabled}
    assert config.read_bytes() == before_config
    assert params.read_bytes() == before_params


def test_workspace_cli_execution_refuses_undeclared_target(fresh_project):
    assert (
        cli_main.run(
            [
                "workspace",
                "execution",
                "missing",
                "--project",
                str(fresh_project),
                "--no-step-subprocess",
            ]
        )
        != 0
    )
    assert not (fresh_project / "missing").exists()
