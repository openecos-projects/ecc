import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data.config_params.floorplan import pdn_defaults
from chipcompiler.data.parameter import Parameters
from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace import Flow, _load_default_floorplan_config


class _Flow:
    def __init__(self, workspace):
        self.workspace = workspace

    def save(self):
        return True


def _workspace(workspace_dir):
    parameters_path = workspace_dir / "home" / "params.toml"
    parameters_path.parent.mkdir(parents=True)
    placeopt_config = workspace_dir / "placement.json"
    placeopt_config.write_text('{"target_density": 0.2}')
    db_config = workspace_dir / "db_ecc.json"
    db_config.write_text('{"INPUT": {"thread_number": 4, "spef_path": "", "vcd_path": ""}}')
    return SimpleNamespace(
        directory=workspace_dir,
        pending_config_resets={},
        pdk=PDK(name="ics55", version="v2"),
        parameters=Parameters(
            path=parameters_path,
            data={
                "pdk": "ics55",
                "design": "gcd",
                "top_module": "gcd",
                "clock": "clk",
            },
        ),
        config={"placeopt": placeopt_config, "db": db_config},
        flow=SimpleNamespace(
            path=parameters_path.parent / "flow.json",
            data={
                "schema_version": 3,
                "steps": [
                    {
                        "name": "synthesis",
                        "tool": "yosys",
                        "state": "Success",
                        "runtime": "",
                        "peak memory (mb)": 0,
                        "category": "PNR",
                        "directory": "synthesis_yosys",
                    },
                    {
                        "name": "placement",
                        "tool": "placeopt",
                        "state": "Success",
                        "runtime": "",
                        "peak memory (mb)": 0,
                        "category": "PNR",
                        "directory": "placement_placeopt",
                    },
                    {
                        "name": "routing",
                        "tool": "placeopt",
                        "state": "Success",
                        "runtime": "",
                        "peak memory (mb)": 0,
                        "category": "PNR",
                        "directory": "routing_placeopt",
                    },
                ],
            },
        ),
    )


def _write_manifest(project_dir: str) -> None:
    project_path = Path(project_dir)
    (project_path / "project.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "design_name": "gcd",
                "root_path": project_dir,
                "base_design": {
                    "pdk": "ics55",
                    "pdk_root": str(project_path / "ics55"),
                    "top_module": "gcd",
                    "clock": "clk",
                    "rtl_list": ["rtl/gcd.v"],
                    "frequency_mhz": 100,
                },
                "workspaces": [
                    {
                        "workspace_id": "baseline",
                        "workspace_path": str(project_path / "baseline"),
                        "status": "success",
                    }
                ],
            }
        )
    )


def test_workspace_lists_mode_dependent_pdn_defaults(
    create_cli_project, monkeypatch, capsys, plain_records
):
    project_dir = create_cli_project()
    _write_manifest(project_dir)
    workspace = _workspace(Path(project_dir) / "baseline")
    floorplan = _load_default_floorplan_config(workspace.pdk)
    floorplan["io_placer"]["mode"] = "io_cell"
    floorplan["pdn_generator"].update(pdn_defaults(workspace.pdk, "io_cell"))
    floorplan["pdn_generator"]["stripe"] = []
    config_path = Path(workspace.directory) / "floorplan_ecc.json"
    config_path.write_text(json.dumps(floorplan))
    workspace.config["floorplan"] = config_path
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _, **_kwargs: workspace
    )

    assert (
        cli_main.run(
            [
                "param",
                "list",
                "--all",
                "--workspace",
                "baseline",
                "--project",
                project_dir,
                "--plain",
            ]
        )
        == 0
    )

    records = {item["id"]: item for item in plain_records(capsys.readouterr().out)}
    for name, default in pdn_defaults(workspace.pdk, "io_cell").items():
        record = records[f"floorplan.pdn_generator.{name}"]
        assert {key: json.loads(record[key]) for key in ("value_literal", "default_literal")} == {
            "value_literal": [] if name == "stripe" else default,
            "default_literal": default,
        }


@pytest.mark.parametrize("enabled", [True, False])
def test_replay_cli_parameter_persists_without_invalidating_or_reordering_flow(
    create_cli_project, monkeypatch, enabled
):
    import tomllib
    from copy import deepcopy

    project_dir = create_cli_project()
    _write_manifest(project_dir)
    workspace = _workspace(Path(project_dir) / "baseline")
    before = deepcopy(workspace.flow.data["steps"])
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _, **_kwargs: workspace
    )
    monkeypatch.setattr(
        "chipcompiler.data.workspace.refresh.refresh_workspace_config", lambda _: True
    )
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _Flow)
    assert (
        cli_main.run(
            [
                "param",
                "set",
                "replay.enabled",
                json.dumps(enabled),
                "--workspace",
                "baseline",
                "--project",
                project_dir,
                "--plain",
            ]
        )
        == 0
    )
    assert workspace.parameters.data["replay"] == {"enabled": enabled}
    assert workspace.flow.data["steps"] == before
    assert json.loads(workspace.flow.path.read_text())["options"]["replay"] == {"enabled": enabled}
    assert tomllib.loads(workspace.parameters.path.read_text())["params"]["replay"] == {
        "enabled": enabled
    }


def test_workspace_sta_output_sdf_round_trip(
    tmp_path, minimal_ics55_pdk_factory, create_cli_project, capsys, plain_records
):
    project = create_cli_project(pdk_root=minimal_ics55_pdk_factory(tmp_path / "pdk"))
    assert cli_main.run(["workspace", "create", "baseline", "--project", project]) == 0
    config = Path(project) / "baseline/config/sta_ecc.json"
    baseline = json.loads(config.read_text())
    assert baseline["output_sdf"] is True
    target = ["--workspace", "baseline", "--project", project, "--plain"]
    capsys.readouterr()

    def param(action, *values):
        assert cli_main.run(["param", action, "sta.output_sdf", *values, *target]) == 0
        return plain_records(capsys.readouterr().out)[0]

    assert param("show")["value"] == "true"
    assert param("set", "false")["from_step"] == "placement"
    assert json.loads(config.read_text()) == {**baseline, "output_sdf": False}
    assert param("show")["value"] == "false"
    assert param("unset")["from_step"] == "placement"
    assert json.loads(config.read_text()) == baseline
    assert param("show")["value"] == "true"


@pytest.mark.parametrize(
    "parameter,key,setting,invalid",
    [
        ("sta.max_parallel_corners", "max_parallel_corners", 13, ("0", "-1", "2.5", "true")),
        ("sta.input_pins", "-input_pins", 0, ("2", "-1", "0.5", "true")),
    ],
)
def test_workspace_sta_setting_replays_into_config(
    create_cli_project, monkeypatch, parameter, key, setting, invalid
):
    from chipcompiler.data.workspace.config_overrides import apply_config_overrides
    from test.tools.ecc.sta_requests import sta_config

    project_dir = create_cli_project()
    workspace_dir = Path(project_dir) / "baseline"
    _write_manifest(project_dir)
    workspace = _workspace(workspace_dir)
    workspace.flow.data["steps"].append(
        {"name": "sta", "state": "Success", "runtime": "", "peak memory (mb)": 0}
    )
    config_path = workspace_dir / "sta.json"
    config = sta_config()
    config_path.write_text(json.dumps(config))
    workspace.config["sta"] = config_path
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _, **_kwargs: workspace
    )
    monkeypatch.setattr(
        "chipcompiler.data.workspace.refresh.refresh_workspace_config",
        lambda current: apply_config_overrides(current.config, current.parameters.data),
    )
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _Flow)
    assert (
        cli_main.run(
            [
                "param",
                "set",
                parameter,
                str(setting),
                "--workspace",
                "baseline",
                "--project",
                project_dir,
                "--plain",
            ]
        )
        == 0
    )
    assert json.loads(config_path.read_text()) == {**config, key: setting}
    assert workspace.flow.data["steps"][-1]["state"] == "Unstart"
    assert workspace.parameters.data["config_overrides"] == {"sta": {key: setting}}
    before = workspace.parameters.path.read_bytes()
    for value in invalid:
        assert (
            cli_main.run(
                [
                    "param",
                    "set",
                    parameter,
                    value,
                    "--workspace",
                    "baseline",
                    "--project",
                    project_dir,
                    "--plain",
                ]
            )
            == 1
        )
        assert workspace.parameters.path.read_bytes() == before
        assert json.loads(config_path.read_text())[key] == setting


def test_workspace_param_set_persists_and_invalidates_suffix(
    capsys, create_cli_project, monkeypatch, plain_records
):
    project_dir = create_cli_project()
    workspace_dir = Path(project_dir) / "baseline"
    _write_manifest(project_dir)
    workspace = _workspace(workspace_dir)
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _path, **_kwargs: workspace
    )
    monkeypatch.setattr(
        "chipcompiler.data.workspace.refresh.refresh_workspace_config", lambda _workspace: None
    )
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _Flow)

    rc = cli_main.run(
        [
            "param",
            "set",
            "placement:place.target_density",
            "0.65",
            "--workspace",
            "baseline",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 0
    record = plain_records(capsys.readouterr().out)[0]
    assert record["value"] == "0.65"
    assert record["from_step"] == "placement"
    assert record["invalidated_steps"] == '["placement", "routing"]'
    assert workspace.parameters.data["step_params"] == {"placement": {"place.target_density": 0.65}}
    assert [step["state"] for step in workspace.flow.data["steps"]] == [
        "Success",
        "Unstart",
        "Unstart",
    ]
    assert "workspace_param_overrides" in workspace.parameters.path.read_text()

    rc = cli_main.run(
        [
            "param",
            "unset",
            "placement:place.target_density",
            "--workspace",
            "baseline",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 0
    assert plain_records(capsys.readouterr().out)[0]["value"] == "0.2"
    # Unset drops the step value again: the step had none before the set.
    assert "step_params" not in workspace.parameters.data


def test_workspace_param_refresh_failure_rolls_back_params(
    capsys, create_cli_project, monkeypatch, plain_records
):
    project_dir = create_cli_project()
    workspace_dir = Path(project_dir) / "baseline"
    _write_manifest(project_dir)
    workspace = _workspace(workspace_dir)
    derived_manifest = workspace_dir / "home" / "config-derived-manifest.json"
    derived_manifest.write_text('{"files":{"cts_ecc.json":{"sha256":"before"}}}')
    manifest_before = derived_manifest.read_bytes()
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _path, **_kwargs: workspace
    )

    def fail_refresh(_workspace):
        raise RuntimeError("config regeneration exploded")

    monkeypatch.setattr(
        "chipcompiler.data.workspace.refresh.refresh_workspace_config", fail_refresh
    )
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _Flow)

    rc = cli_main.run(
        [
            "param",
            "set",
            "placement:place.target_density",
            "0.65",
            "--workspace",
            "baseline",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 1
    record = plain_records(capsys.readouterr().out)[0]
    assert record["error"] == "workspace_param_refresh_failed"
    # The parameter mutation was already persisted when the refresh failed;
    # the rollback must put params.toml back, not leave new parameters
    # paired with old configs and an untouched ledger. params.toml did not
    # exist before the mutation, so restoring it means removing it again.
    assert not workspace.parameters.path.exists()
    assert derived_manifest.read_bytes() == manifest_before
    assert [step["state"] for step in workspace.flow.data["steps"]] == [
        "Success",
        "Success",
        "Success",
    ]


def test_workspace_param_list_honors_step_filter(
    capsys, create_cli_project, monkeypatch, plain_records
):
    project_dir = create_cli_project()
    workspace_dir = Path(project_dir) / "baseline"
    _write_manifest(project_dir)
    workspace = _workspace(workspace_dir)
    workspace.parameters.data["workspace_param_overrides"] = [
        {"key": "place.target_density", "baseline": 0.2, "value": 0.65}
    ]
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _path, **_kwargs: workspace
    )

    rc = cli_main.run(
        [
            "param",
            "list",
            "--workspace",
            "baseline",
            "--step",
            "placement",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 0
    record = plain_records(capsys.readouterr().out)[0]
    assert record["id"] == "place.target_density"
    assert record["value_literal"] == "0.2"


@pytest.mark.parametrize("mode", [[], ["--plain"], ["--json"]])
@pytest.mark.parametrize("options", [[], ["--all"]])
def test_workspace_param_list_floorplan_alias(
    capsys, create_cli_project, monkeypatch, mode, options
):
    project_dir = create_cli_project()
    _write_manifest(project_dir)
    workspace = _workspace(Path(project_dir) / "baseline")
    workspace.flow.data["steps"].insert(1, {"name": "pre_floorplan", "tool": "ecc"})
    config = workspace.directory / "floorplan_ecc.json"
    config.write_text(json.dumps(_load_default_floorplan_config(workspace.pdk)))
    workspace.config["floorplan"] = config
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _path, **_kwargs: workspace
    )
    args = ["param", "list", "--workspace", "baseline", "--project", project_dir, *mode, *options]

    assert cli_main.run([*args, "--step", "pre_floorplan"]) == 0
    expected = capsys.readouterr()
    if options:
        assert "floorplan.core_util" in expected.out
    elif mode == ["--plain"]:
        assert "step_id=pre_floorplan" in expected.out
    assert cli_main.run([*args, "--step", "floorplan"]) == 0
    assert capsys.readouterr() == expected


@pytest.mark.parametrize("mode", [[], ["--plain"], ["--json"]])
@pytest.mark.parametrize("options", [[], ["--all"]])
@pytest.mark.parametrize("step", ["bogus", "cts", "floorplan"])
def test_workspace_param_list_rejects_unknown_step(
    capsys, create_cli_project, monkeypatch, plain_records, mode, options, step
):
    project_dir = create_cli_project()
    _write_manifest(project_dir)
    workspace = _workspace(Path(project_dir) / "baseline")
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _path, **_kwargs: workspace
    )
    args = ["param", "list", "--workspace", "baseline", "--project", project_dir, *mode, *options]

    assert cli_main.run([*args, "--step", step]) == 1

    captured = capsys.readouterr()
    expected = [{"kind": "error", "error": "unknown_step", "step": step}]
    if mode == ["--plain"]:
        assert plain_records(captured.err) == expected
    elif mode == ["--json"]:
        assert json.loads(captured.out) == expected
    else:
        assert "unknown_step" in captured.out
        assert f"step: {step}" in captured.out


def test_workspace_param_list_matches_first_step_configuration(
    capsys, create_cli_project, monkeypatch, plain_records, synthesis_parameter_ids
):
    project_dir = create_cli_project()
    workspace_dir = Path(project_dir) / "baseline"
    _write_manifest(project_dir)
    workspace = _workspace(workspace_dir)
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _path, **_kwargs: workspace
    )

    rc = cli_main.run(
        [
            "param",
            "list",
            "--workspace",
            "baseline",
            "--step",
            "synthesis",
            "--all",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 0
    records = plain_records(capsys.readouterr().out)
    assert [record["id"] for record in records] == synthesis_parameter_ids
    assert records[0]["record"] == "parameter"
    assert records[0]["step_id"] == "synthesis"
    assert records[0]["type"] == "float"
    assert records[0]["applies_to"] == "synthesis"
    assert records[0]["value_literal"] == "100.0"


def test_workspace_param_list_hydrates_persisted_flow_ledger(
    capsys, create_cli_project, monkeypatch, plain_records, synthesis_parameter_ids
):
    project_dir = create_cli_project()
    workspace_dir = Path(project_dir) / "baseline"
    _write_manifest(project_dir)
    workspace = _workspace(workspace_dir)
    flow_data = workspace.flow.data
    workspace.flow = Flow(path=workspace_dir / "home" / "flow.json")
    assert workspace.flow.path is not None
    workspace.flow.path.parent.mkdir(parents=True, exist_ok=True)
    workspace.flow.path.write_text(json.dumps(flow_data), encoding="utf-8")
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _path, **_kwargs: workspace
    )

    rc = cli_main.run(
        [
            "param",
            "list",
            "--workspace",
            "baseline",
            "--step",
            "synthesis",
            "--all",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 0
    records = plain_records(capsys.readouterr().out)
    assert [record["id"] for record in records] == synthesis_parameter_ids
    assert records[0]["step_id"] == "synthesis"


def test_snapshot_toggle_persists_without_invalidating_successful_steps(
    create_cli_project, monkeypatch
):
    from chipcompiler.data.flow.options import sync_flow_options_projection
    from chipcompiler.data.parameter import load_parameter

    project_dir = create_cli_project()
    _write_manifest(project_dir)
    workspace = _workspace(Path(project_dir) / "baseline")
    workspace.parameters.data["geometry"] = {"clock_tree": True}
    workspace.flow.data["options"] = {
        "custom": "retained",
        "geometry": {"custom": "retained"},
        "replay": {"custom": "retained"},
    }
    steps = deepcopy(workspace.flow.data["steps"])
    monkeypatch.setattr(
        "chipcompiler.storage.workspace.load_workspace", lambda _, **_kwargs: workspace
    )
    monkeypatch.setattr(
        "chipcompiler.data.workspace.refresh.refresh_workspace_config", lambda _: None
    )
    monkeypatch.setattr("chipcompiler.engine.EngineFlow", _Flow)

    for arguments, enabled in [
        (["set", "geometry.snapshot", "false"], False),
        (["unset", "geometry.snapshot"], True),
    ]:
        assert (
            cli_main.run(
                [
                    "param",
                    *arguments,
                    "--project",
                    project_dir,
                    "--workspace",
                    "baseline",
                    "--plain",
                ]
            )
            == 0
        )
        assert workspace.parameters.path is not None
        workspace.parameters = load_parameter(workspace.parameters.path)
        sync_flow_options_projection(workspace)
        assert workspace.flow.data["steps"] == steps
        expected = {
            "custom": "retained",
            "geometry": {
                "custom": "retained",
                "mode": "eager" if enabled else "off",
                "snapshot": enabled,
                "clock_tree": enabled,
            },
            "replay": {"custom": "retained", "enabled": enabled},
        }
        assert workspace.flow.data["options"] == expected
        assert json.loads(workspace.flow.path.read_text())["options"] == expected
