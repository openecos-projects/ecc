import os
from pathlib import Path
from types import SimpleNamespace

from chipcompiler.cli import main as cli_main
from chipcompiler.data.workspace.config import load_workspace_config
from chipcompiler.engine import EngineFlow
from chipcompiler.rtl2gds.builder import build_flow_range
from chipcompiler.utility import json_read

ROUTABILITY_ONLY_PLACEMENT = {
    "place.timing_opt_enabled": 0,
    "place.diff_timing_driven_placement": 0,
    "place.differentiable_timing_obj": 0,
    "place.with_sta": 0,
    "place.timing_eval_flag": 0,
    "place.enable_net_weighting": 0,
    "place.pin2pin_net_weighting": 0,
    "place.detailed_place_flag": 0,
}


class TestRun:
    def test_run_calls_create_workspace(self, tmp_path, create_cli_project, flow_mocks):
        project_dir = create_cli_project()

        rc = cli_main.run(["run", "--project", project_dir])
        assert rc == 0
        assert flow_mocks.capture["create_kwargs"]["directory"] == os.path.join(
            project_dir, "default"
        )

    def test_fresh_workspace_snapshot_uses_manifest_workspace_id(
        self,
        tmp_path,
        monkeypatch,
        create_cli_project,
        flow_mocks,
    ):
        project_dir = create_cli_project()
        workspace = SimpleNamespace(
            directory=os.path.join(project_dir, "ws_0001"),
            flow=SimpleNamespace(data={"schema_version": 3, "steps": []}),
        )
        captured = {}

        monkeypatch.setattr(
            "chipcompiler.storage.workspace.create_workspace", lambda **_kwargs: workspace
        )
        monkeypatch.setattr(
            "chipcompiler.data.flow.options.sync_flow_options_projection",
            lambda _workspace, **_kwargs: False,
        )
        monkeypatch.setattr(
            "chipcompiler.engine.snapshot.store.create_engineering_snapshot",
            lambda _workspace, **kwargs: (
                captured.update(kwargs)
                or {"workspaceId": kwargs["workspace_id"], "workspaceRevision": 1}
            ),
        )
        monkeypatch.setattr(
            "chipcompiler.engine.workspace.lifecycle.write_workspace_command",
            lambda *_args, **_kwargs: None,
        )

        rc = cli_main.run(
            [
                "workspace",
                "create",
                "ws_0001",
                "--project",
                project_dir,
                "--no-wait",
            ]
        )

        assert rc == 0
        assert captured["workspace_id"] == "ws_0001"

    def test_run_adds_flow_steps_when_no_init(self, tmp_path, create_cli_project, flow_mocks):
        project_dir = create_cli_project()

        rc = cli_main.run(["run", "--project", project_dir])
        assert rc == 0
        assert len(flow_mocks.flow.instances[0].added_steps) > 0

    def test_run_calls_create_and_run(self, tmp_path, create_cli_project, flow_mocks):
        project_dir = create_cli_project()

        rc = cli_main.run(["run", "--project", project_dir])
        assert rc == 0
        assert flow_mocks.flow.instances[0].create_called
        assert flow_mocks.flow.instances[0].run_called

    def test_run_overwrite_removes_existing(
        self, tmp_path, create_cli_project, create_flow_json, flow_mocks
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir, profile="main")

        rc = cli_main.run(["run", "--project", project_dir, "--overwrite"])
        assert rc == 0

    def test_run_fails_if_target_dir_exists_without_overwrite(
        self, tmp_path, create_cli_project, capsys, mock_pdk_validation, plain_records
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir)

        rc = cli_main.run(["run", "--project", project_dir, "--plain"])

        assert rc == 1
        record = plain_records(capsys.readouterr().out)[0]
        assert record["error"] == "run_exists"
        assert record["workspace_id"] == "default"

    def test_run_fails_on_config_error(self, tmp_path):
        project_dir = tmp_path / "bad"
        project_dir.mkdir()
        (project_dir / "ecc.toml").write_text("[design]\n")
        rc = cli_main.run(["run", "--project", str(project_dir)])
        assert rc == 1

    def test_run_fails_when_create_workspace_returns_none(
        self, tmp_path, monkeypatch, create_cli_project, flow_mocks
    ):
        project_dir = create_cli_project()

        def fake_create(**kwargs):
            return None

        monkeypatch.setattr("chipcompiler.storage.workspace.create_workspace", fake_create)
        rc = cli_main.run(["run", "--project", project_dir])
        assert rc == 1

    def test_run_fails_when_run_steps_false(self, tmp_path, create_cli_project, flow_mocks):
        project_dir = create_cli_project()
        flow_mocks.flow.run_steps_value = False

        rc = cli_main.run(["run", "--project", project_dir])
        assert rc == 1

    def test_run_plain_uses_non_progress_path(
        self, tmp_path, capsys, create_cli_project, flow_mocks, plain_records
    ):
        project_dir = create_cli_project()

        rc = cli_main.run(["run", "--project", project_dir, "--plain"])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["status"] == "success"
        assert flow_mocks.flow.instances[0].run_called

    def test_run_plain_no_progress_on_stderr(
        self, tmp_path, capsys, create_cli_project, flow_mocks
    ):
        project_dir = create_cli_project()

        rc = cli_main.run(["run", "--project", project_dir, "--plain"])
        assert rc == 0
        err = capsys.readouterr().err
        assert "step=" not in err

    def test_run_preserves_final_records(
        self, tmp_path, capsys, create_cli_project, flow_mocks, plain_records
    ):
        project_dir = create_cli_project()

        rc = cli_main.run(["run", "--project", project_dir, "--plain"])
        assert rc == 0
        record = plain_records(capsys.readouterr().out)[0]
        assert record["workspace_id"] == "default"
        assert record["status"] == "success"
        assert "inspect_cmd" in record
        assert "metrics_cmd" not in record
        assert "log_cmd" in record


class TestRunFlowPreset:
    def test_run_overwrite_rebuilds_flow_with_new_preset(
        self,
        tmp_path,
        monkeypatch,
        create_cli_project,
        create_flow_json,
        flow_mocks,
        set_flow_preset,
        patch_all_flow_builders,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir, profile="main")
        set_flow_preset(project_dir, "syn_sta")
        markers = patch_all_flow_builders(monkeypatch)

        rc = cli_main.run(["run", "--project", project_dir, "--overwrite"])

        assert rc == 0
        assert flow_mocks.flow.instances[0].added_steps == markers["build_syn_sta_flow"]

    def test_run_preset_flag_overrides_toml(
        self, tmp_path, monkeypatch, create_cli_project, flow_mocks, patch_all_flow_builders
    ):
        project_dir = create_cli_project()
        markers = patch_all_flow_builders(monkeypatch)

        rc = cli_main.run(["run", "--project", project_dir, "--preset", "syn_sta"])

        assert rc == 0
        assert flow_mocks.flow.instances[0].added_steps == markers["build_syn_sta_flow"]

    def test_run_preset_flag_does_not_edit_toml(
        self, tmp_path, monkeypatch, create_cli_project, flow_mocks, patch_all_flow_builders
    ):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            before = f.read()
        patch_all_flow_builders(monkeypatch)

        rc = cli_main.run(["run", "--project", project_dir, "--preset", "syn_sta"])

        assert rc == 0
        with open(toml_path) as f:
            assert f.read() == before

    def test_run_preset_flag_rejects_unknown_preset(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        flow_mocks,
        patch_all_flow_builders,
        plain_records,
    ):
        project_dir = create_cli_project()
        patch_all_flow_builders(monkeypatch)

        rc = cli_main.run(["run", "--project", project_dir, "--preset", "bogus", "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "unsupported_preset"
        assert record["preset"] == "bogus"
        assert "rtl2gds" in record["presets"]
        assert flow_mocks.capture["create_kwargs"] is None

    def test_run_forwards_pdk_overrides(self, tmp_path, create_cli_project, flow_mocks):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path, "a") as f:
            f.write('\n[pdk.overrides]\ndont_use = ["ICG*"]\n')

        rc = cli_main.run(["run", "--project", project_dir])
        assert rc == 0
        create_kwargs = flow_mocks.capture["create_kwargs"]
        assert create_kwargs is not None
        assert create_kwargs["pdk_overrides"] == {"dont_use": ["ICG*"]}

    def test_run_forwards_resolved_pdk_override_paths(
        self, tmp_path, create_cli_project, flow_mocks
    ):
        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path, "a") as f:
            f.write(
                "\n[pdk.overrides]\n"
                'sdc = "constraints/design.sdc"\n'
                'lefs = ["IP/STD_cell/x.lef"]\n'
                f'spef = "{tmp_path}/absolute.spef"\n'
                'dont_use = ["ICG*"]\n'
            )

        rc = cli_main.run(["run", "--project", project_dir])

        assert rc == 0
        create_kwargs = flow_mocks.capture["create_kwargs"]
        assert create_kwargs is not None
        assert create_kwargs["pdk_overrides"] == {
            "sdc": os.path.join(project_dir, "constraints", "design.sdc"),
            "lefs": [os.path.join(str(tmp_path / "ics55"), "IP", "STD_cell", "x.lef")],
            "spef": str(tmp_path / "absolute.spef"),
            "dont_use": ["ICG*"],
        }

    def test_run_forwards_absolute_paths_with_relative_env_pdk_root(
        self, tmp_path, monkeypatch, create_cli_project, flow_mocks
    ):
        project_dir = create_cli_project(pdk_root="")
        (tmp_path / "ics55").mkdir(exist_ok=True)
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path, "a") as f:
            f.write('\n[pdk.overrides]\nlefs = ["IP/STD_cell/x.lef"]\n')
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("ECC_PDK_ROOT", "ics55")

        rc = cli_main.run(["run", "--project", project_dir])

        assert rc == 0
        create_kwargs = flow_mocks.capture["create_kwargs"]
        assert create_kwargs is not None
        assert create_kwargs["pdk_overrides"] == {
            "lefs": [os.path.join(str(tmp_path / "ics55"), "IP", "STD_cell", "x.lef")],
        }


def test_routability_only_run_and_resume(
    tmp_path, create_cli_project, minimal_ics55_pdk_factory, mock_pdk_validation, monkeypatch
):
    mock_pdk_validation()
    project = Path(create_cli_project(pdk_root=minimal_ics55_pdk_factory(tmp_path / "pdk")))
    with (project / "ecc.toml").open("a") as config:
        config.write('skip_steps = ["diff_opt"]\n')
    create_steps = EngineFlow.create_step_workspaces
    monkeypatch.setattr(
        EngineFlow,
        "create_step_workspaces",
        lambda self, **_: create_steps(self, executable_steps=set(), initialize_config=False),
    )
    monkeypatch.setattr(EngineFlow, "run_steps", lambda self, **_: True)

    workspace = project / "route"
    run = ["run", "--project", str(project), "--workspace", str(workspace)]
    bounds = ["--from", "synthesis", "--to", "routing"]
    assert cli_main.run([*run, "--routability-only", *bounds, "--plain"]) == 0
    params = load_workspace_config(workspace)
    skipped = ["preplace", "diff_opt", "diff_sizing", "timing_optimization"]
    assert params["_flow"] == {"start": "synthesis", "end": "routing", "skip_steps": skipped}
    assert params["step_params"]["placement"] == ROUTABILITY_ONLY_PLACEMENT
    expected = build_flow_range("synthesis", "routing", skip=skipped)
    steps = json_read(workspace / "home" / "flow.json")["steps"]
    assert [step["name"] for step in steps] == [str(name) for name, _, _ in expected]
    assert cli_main.run([*run, "--resume", "--plain"]) == 0
