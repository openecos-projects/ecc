import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data.workspace.config import load_workspace_config
from chipcompiler.engine import EngineFlow, StepRunResult
from chipcompiler.rtl2gds.builder import build_flow_range
from chipcompiler.utility import json_read
from test.flow_fixture import step_fields

PLACEMENT_CRASH = {
    "kind": "tool_crash",
    "summary": "Segmentation fault (core dumped)",
    "message": "placement(dreamplace) worker exited with code -11.",
    "log": "06_placement_dreamplace/log/placement.log",
    "evidence": [{"line": 812, "level": "crash", "text": "Segmentation fault (core dumped)"}],
}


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

        monkeypatch.setattr("chipcompiler.data.create_workspace", lambda **_kwargs: workspace)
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

        monkeypatch.setattr("chipcompiler.data.create_workspace", fake_create)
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


class TestWorkspaceRun:
    @pytest.fixture
    def workspace_mocks(self, monkeypatch, tmp_path, create_cli_project, mock_pdk_validation):
        # The workspace must exist on disk under the project as a recognized
        # workspace (canonical-chain ledger + params.toml flow target): the
        # locked execution path refuses selectors on a fresh target, and
        # classify/reconcile run against the real ledger before the mocks
        # take over.
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "workspace")
        home = os.path.join(run_dir, "home")
        os.makedirs(home)
        from chipcompiler.data.workspace.config import save_workspace_config
        from chipcompiler.rtl2gds.builder import build_rtl2gds_flow

        chain = [
            (step.value if hasattr(step, "value") else str(step), str(tool))
            for step, tool, _state in build_rtl2gds_flow()
        ]
        steps = [
            {
                "name": name,
                "tool": tool,
                "state": "Success",
                **step_fields(name, tool),
            }
            for name, tool in chain
        ]
        steps[-1]["state"] = "Unstart"  # something left to resume
        flow_data = {"schema_version": 3, "steps": steps}
        with open(os.path.join(home, "flow.json"), "w") as f:
            json.dump(flow_data, f)
        assert save_workspace_config(
            run_dir,
            {
                "pdk": "ics55",
                "design": "gcd",
                "top_module": "gcd",
                "clock": "clk",
                "pdk_root": str(tmp_path / "ics55"),
            },
            {"preset": "rtl2gds"},
        )
        seen = SimpleNamespace(
            project=project_dir,
            run_dir=run_dir,
            load_path=None,
            has_init=True,
            selected_error=None,
            selected=None,
            create_calls=0,
            executable=None,
            only=None,
            from_step=None,
            resume=False,
            bounded_through=None,
            event_sinks=[],
            max_parallel_steps=[],
            result=StepRunResult(ok=True, executed=("placement",)),
            flow_data=flow_data,
        )

        class Flow:
            def __init__(self, workspace):
                self.workspace = workspace

            def has_init(self):
                return seen.has_init

            def load(self):
                return True

            def create_step_workspaces(self, *, executable_steps=None):
                seen.create_calls += 1
                seen.executable = executable_steps

        def selected_step_names(flow, *, from_step=None, through=None, only=None, force=False):
            if seen.selected_error is not None:
                raise seen.selected_error
            seen.bounded_through = through
            seen.selected = {"from_step": from_step, "only": only, "force": force}
            if only is not None:
                return [] if not force else [only]
            if from_step is not None:
                return [from_step, "cts"]
            return ["placement", "cts"]

        def run_only(flow, name, *, force=False, event_sink=None):
            seen.only = (name, force)
            seen.max_parallel_steps.append(flow.max_parallel_steps)
            seen.event_sinks.append(event_sink)
            return seen.result

        def run_from(flow, name, *, through=None, event_sink=None):
            seen.from_step = name
            seen.max_parallel_steps.append(flow.max_parallel_steps)
            seen.event_sinks.append(event_sink)
            return seen.result

        def run_resume(flow, *, through=None, event_sink=None):
            seen.resume_through = through
            seen.resume = True
            seen.max_parallel_steps.append(flow.max_parallel_steps)
            seen.event_sinks.append(event_sink)
            return seen.result

        def fake_load_workspace(path):
            seen.load_path = path
            return SimpleNamespace(name="workspace", flow=SimpleNamespace(data=seen.flow_data))

        monkeypatch.setattr("chipcompiler.data.load_workspace", fake_load_workspace)
        monkeypatch.setattr("chipcompiler.engine.EngineFlow", Flow)
        monkeypatch.setattr("chipcompiler.engine.rerun.selected_step_names", selected_step_names)
        monkeypatch.setattr("chipcompiler.engine.rerun.run_only", run_only)
        monkeypatch.setattr("chipcompiler.engine.rerun.run_from", run_from)
        monkeypatch.setattr("chipcompiler.engine.rerun.run_resume", run_resume)
        monkeypatch.setattr(
            "chipcompiler.data.create_workspace",
            lambda **_kwargs: pytest.fail("workspace mode must not create a workspace"),
        )
        return seen

    def test_only_force_wiring(self, workspace_mocks, capsys, plain_records):
        rc = cli_main.run(
            [
                "run",
                "--project",
                workspace_mocks.project,
                "--workspace",
                "workspace",
                "--only",
                "placement",
                "--force",
                "--plain",
            ]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 0
        assert workspace_mocks.load_path == workspace_mocks.run_dir
        assert workspace_mocks.selected == {"from_step": None, "only": "placement", "force": True}
        assert workspace_mocks.executable == {"placement"}
        assert workspace_mocks.only == ("placement", True)
        assert record["workspace_id"] == "workspace"
        assert record["status"] == "success"
        assert record["workspace"] == workspace_mocks.run_dir
        assert record["executed_steps"] == '["placement"]'
        assert record["no_op"] == "false"

    def test_default_selector_is_resume(self, workspace_mocks):
        rc = cli_main.run(
            [
                "run",
                "--project",
                workspace_mocks.project,
                "--workspace",
                "workspace",
                "--resume",
            ]
        )

        assert rc == 0
        assert workspace_mocks.selected == {"from_step": None, "only": None, "force": False}
        # The default resume is bounded to the reconciled target's last step.
        assert workspace_mocks.bounded_through == "harden"
        assert workspace_mocks.executable == {"placement", "cts"}
        assert workspace_mocks.resume is True

    def test_resume_through_selected_step(self, workspace_mocks):
        assert (
            cli_main.run(
                [
                    "run",
                    "--project",
                    workspace_mocks.project,
                    "--workspace",
                    "workspace",
                    "--resume",
                    "--to",
                    "cts",
                ]
            )
            == 0
        )
        assert workspace_mocks.bounded_through == workspace_mocks.resume_through == "cts"

    def test_from_step_wiring(self, workspace_mocks):
        rc = cli_main.run(
            [
                "run",
                "--project",
                workspace_mocks.project,
                "--workspace",
                "workspace",
                "--from",
                "cts",
            ]
        )

        assert rc == 0
        assert workspace_mocks.from_step == "cts"
        assert workspace_mocks.executable == {"cts"}

    @pytest.mark.parametrize(
        "selectors",
        [["--resume"], ["--from", "cts"], ["--only", "placement", "--force"]],
    )
    @pytest.mark.parametrize("declared", [None, 2])
    def test_the_engine_gets_the_projects_max_parallel_steps(
        self, workspace_mocks, selectors, declared
    ):
        from chipcompiler.data import DEFAULT_MAX_PARALLEL_STEPS

        if declared is not None:
            with open(os.path.join(workspace_mocks.project, "ecc.toml"), "a") as f:
                f.write(f"max_parallel_steps = {declared}\n")

        rc = cli_main.run(
            ["run", "--project", workspace_mocks.project, "--workspace", "workspace", *selectors]
        )

        assert rc == 0
        assert workspace_mocks.max_parallel_steps == [declared or DEFAULT_MAX_PARALLEL_STEPS]

    def test_an_invalid_max_parallel_steps_fails_before_the_engine_runs(
        self, workspace_mocks, capsys
    ):
        with open(os.path.join(workspace_mocks.project, "ecc.toml"), "a") as f:
            f.write("max_parallel_steps = 0\n")

        rc = cli_main.run(
            ["run", "--project", workspace_mocks.project, "--workspace", "workspace", "--resume"]
        )

        assert rc == 1
        assert "flow.max_parallel_steps must be an integer >= 1" in capsys.readouterr().out
        assert workspace_mocks.max_parallel_steps == []

    @pytest.mark.parametrize(
        "selectors",
        [
            [],
            ["--resume"],
            ["--from", "cts"],
            ["--only", "placement", "--force"],
        ],
    )
    def test_tty_run_attaches_step_progress_sink(
        self,
        workspace_mocks,
        monkeypatch,
        selectors,
    ):
        monkeypatch.setattr(
            "chipcompiler.cli.rendering.progress.should_enable_run_progress",
            lambda ctx, stderr: True,
        )

        rc = cli_main.run(
            [
                "run",
                "--project",
                workspace_mocks.project,
                "--workspace",
                "workspace",
                *selectors,
            ]
        )

        assert rc == 0
        assert len(workspace_mocks.event_sinks) == 1
        assert workspace_mocks.event_sinks[0] is not None

    def test_noop_selection_skips_workspace_rebuild(self, workspace_mocks, capsys, plain_records):
        workspace_mocks.result = StepRunResult(ok=True, executed=())

        rc = cli_main.run(
            [
                "run",
                "--project",
                workspace_mocks.project,
                "--workspace",
                "workspace",
                "--only",
                "placement",
                "--plain",
            ]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 0
        assert workspace_mocks.create_calls == 0
        assert workspace_mocks.only == ("placement", False)
        assert record == {
            "workspace_id": "workspace",
            "status": "success",
            "workspace": workspace_mocks.run_dir,
            "executed_steps": "[]",
            "no_op": "true",
        }

    def test_failed_run_reports_failed_step_and_resume(
        self, workspace_mocks, capsys, plain_records
    ):
        workspace_mocks.result = StepRunResult(ok=False, executed=(), failed="placement")
        placement = next(
            step for step in workspace_mocks.flow_data["steps"] if step["name"] == "placement"
        )
        placement["failure"] = PLACEMENT_CRASH

        rc = cli_main.run(
            [
                "run",
                "--project",
                workspace_mocks.project,
                "--workspace",
                "workspace",
                "--only",
                "placement",
                "--plain",
            ]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record == {
            "workspace_id": "workspace",
            "status": "failed",
            "workspace": workspace_mocks.run_dir,
            "executed_steps": "[]",
            "no_op": "false",
            "failed_step": "placement",
            "failure_kind": "tool_crash",
            "reason": "Segmentation fault (core dumped)",
            "reason_log": "06_placement_dreamplace/log/placement.log:812",
            "log_cmd": (
                f"ecc log placement --project {workspace_mocks.project} --workspace workspace"
            ),
            "resume_cmd": (
                f"ecc run --project {workspace_mocks.project} --workspace workspace --resume"
            ),
        }

    def test_a_run_reports_the_notices_of_the_steps_it_ran(
        self, workspace_mocks, capsys, plain_records
    ):
        workspace_mocks.result = StepRunResult(ok=True, executed=("placement",))
        for step in workspace_mocks.flow_data["steps"]:
            step["notices"] = [{"code": f"{step['name']}.notice", "message": "ignored"}]

        rc = cli_main.run(
            ["run", "--project", workspace_mocks.project, "--workspace", "workspace", "--plain"]
        )

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert [r for r in records if r.get("kind") == "warning"] == [
            {
                "kind": "warning",
                "warning": "placement.notice",
                "steps": '["placement"]',
                "reason": "ignored",
            }
        ]

    def test_failed_run_json_carries_the_failure_record(self, workspace_mocks, capsys):
        workspace_mocks.result = StepRunResult(ok=False, executed=(), failed="placement")
        placement = next(
            step for step in workspace_mocks.flow_data["steps"] if step["name"] == "placement"
        )
        placement["failure"] = PLACEMENT_CRASH

        rc = cli_main.run(
            [
                "run",
                "--project",
                workspace_mocks.project,
                "--workspace",
                "workspace",
                "--only",
                "placement",
                "--json",
            ]
        )

        record = json.loads(capsys.readouterr().out)[0]
        assert rc == 1
        assert (record["failure_kind"], record["failure"]) == ("tool_crash", PLACEMENT_CRASH)

    def test_invalid_workspace(self, tmp_path, capsys, plain_records):
        rc = cli_main.run(["run", "--workspace", str(tmp_path / "missing"), "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "missing_config"

    def test_missing_flow(self, workspace_mocks, capsys, plain_records):
        workspace_mocks.has_init = False

        rc = cli_main.run(
            [
                "run",
                "--project",
                workspace_mocks.project,
                "--workspace",
                "workspace",
                "--resume",
                "--plain",
            ]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "missing_flow"

    def test_unknown_step(self, workspace_mocks, capsys, plain_records):
        workspace_mocks.selected_error = ValueError("unknown step 'bogus'")

        rc = cli_main.run(
            [
                "run",
                "--project",
                workspace_mocks.project,
                "--workspace",
                "workspace",
                "--only",
                "bogus",
                "--plain",
            ]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "unknown_step"
        assert "bogus" in record["reason"]

    @pytest.mark.parametrize(
        "argv,error",
        [
            (["--workspace", "w", "--resume", "--only", "placement"], "selector_conflict"),
            (["--workspace", "w", "--from", "placement", "--only", "cts"], "selector_conflict"),
            (["--workspace", "w", "--from", "placement", "--resume"], "selector_conflict"),
            (
                ["--workspace", "w", "--from", "placement", "--to", "routing", "--resume"],
                "selector_conflict",
            ),
            (
                [
                    "--workspace",
                    "w",
                    "--from",
                    "placement",
                    "--to",
                    "routing",
                    "--only",
                    "placement",
                ],
                "selector_conflict",
            ),
            (
                ["--workspace", "w", "--from", "placement", "--to", "routing", "--force"],
                "selector_conflict",
            ),
            (
                [
                    "--workspace",
                    "w",
                    "--from",
                    "placement",
                    "--to",
                    "routing",
                    "--preset",
                    "rtl2gds",
                ],
                "selector_conflict",
            ),
            (["--workspace", "w", "--to", "routing"], "flow_range_requires_pair"),
            (["--workspace", "w", "--force"], "force_requires_only"),
            (["--resume"], "selector_requires_workspace"),
            (["--only", "placement"], "selector_requires_workspace"),
            (["--from", "placement"], "flow_range_requires_pair"),
        ],
    )
    def test_option_conflicts(
        self, argv, error, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        monkeypatch.setattr(
            "chipcompiler.data.load_workspace",
            lambda _path: pytest.fail("conflicts must be rejected before workspace load"),
        )

        rc = cli_main.run(["run", "--project", project_dir, *argv, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == error


class TestWorkspaceNoOp:
    def test_complete_workspace_resume_is_noop(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        minimal_ics55_pdk_factory,
        plain_records,
    ):
        import json as _json

        from chipcompiler.data.workspace.config import save_workspace_config

        pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
        project_dir = create_cli_project(pdk_root=pdk_root)
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )
        workspace = os.path.join(project_dir, "workspace")
        home = os.path.join(workspace, "home")
        os.makedirs(home)
        from chipcompiler.rtl2gds.builder import build_rtl2gds_flow

        chain = [
            (step.value if hasattr(step, "value") else str(step), str(tool))
            for step, tool, _state in build_rtl2gds_flow()
        ]
        steps = [
            {
                "name": name,
                "tool": tool,
                "state": "Success",
                **step_fields(name, tool),
            }
            for name, tool in chain
        ]
        with open(os.path.join(home, "flow.json"), "w") as f:
            _json.dump({"schema_version": 3, "steps": steps}, f)
        assert save_workspace_config(
            workspace,
            {
                "pdk": "ics55",
                "pdk_root": str(pdk_root),
                "design": "gcd",
                "top_module": "gcd",
                "clock": "clk",
            },
            {"preset": "rtl2gds"},
        )
        monkeypatch.setattr(
            "chipcompiler.engine.rerun.run_resume",
            lambda flow, **_kwargs: (_ for _ in ()).throw(
                AssertionError("a complete flow must not execute on a no_op reconcile")
            ),
        )

        rc = cli_main.run(
            ["run", "--project", project_dir, "--workspace", "workspace", "--resume", "--plain"]
        )

        assert rc == 0
        record = plain_records(capsys.readouterr().out)[0]
        assert record["status"] == "success"
        assert record["no_op"] == "true"
        # The adopted narrower target replaced the stale wider one.
        assert load_workspace_config(workspace)["_flow"] == {"preset": "rtl2gds"}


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
