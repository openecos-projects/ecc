import os
from typing import Any

from chipcompiler.cli import main as cli_main


class TestRunSet:
    def test_run_set_override(self, tmp_path, monkeypatch, capsys, create_cli_project):
        from types import SimpleNamespace

        project_dir = create_cli_project()
        workspace_obj = SimpleNamespace(name="workspace")
        capture: dict[str, Any] = {"kwargs": None}

        def fake_create(**kwargs):
            capture["kwargs"] = kwargs
            return workspace_obj

        monkeypatch.setattr("chipcompiler.storage.workspace.create_workspace", fake_create)
        monkeypatch.setattr(
            "chipcompiler.engine.EngineFlow",
            type(
                "DummyFlow",
                (),
                {
                    "__init__": lambda self, workspace: None,
                    "has_init": lambda self: False,
                    "add_step": lambda self, **kw: None,
                    "create_step_workspaces": lambda self: None,
                    "run_steps": lambda self: True,
                },
            ),
        )
        monkeypatch.setattr(
            "chipcompiler.rtl2gds.builder.build_rtl2gds_flow",
            lambda *, skip=(), lec_engine=None, **_: [("synthesis", "yosys", "Unstart")],
        )
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )
        monkeypatch.setattr(
            "chipcompiler.cli.rendering.progress.should_enable_run_progress",
            lambda *a, **kw: False,
        )

        rc = cli_main.run(
            [
                "run",
                "--project",
                project_dir,
                "--set",
                "placement:place.target_density=0.65",
            ]
        )
        assert rc == 0

        params = capture["kwargs"]["parameters"]
        assert params["step_params"] == {"placement": {"place.target_density": 0.65}}

    def test_run_set_direct_config_and_pdk_overrides(
        self, tmp_path, monkeypatch, capsys, create_cli_project
    ):
        from types import SimpleNamespace

        project_dir = create_cli_project()
        (tmp_path / "process.tech").touch()
        capture: dict[str, Any] = {"kwargs": None}

        def fake_create(**kwargs):
            capture["kwargs"] = kwargs
            return SimpleNamespace(name="workspace")

        monkeypatch.setattr("chipcompiler.storage.workspace.create_workspace", fake_create)
        monkeypatch.setattr(
            "chipcompiler.engine.EngineFlow",
            type(
                "DummyFlow",
                (),
                {
                    "__init__": lambda self, workspace: None,
                    "has_init": lambda self: False,
                    "add_step": lambda self, **kw: None,
                    "create_step_workspaces": lambda self: None,
                    "run_steps": lambda self: True,
                },
            ),
        )
        monkeypatch.setattr(
            "chipcompiler.rtl2gds.builder.build_rtl2gds_flow",
            lambda *, skip=(), lec_engine=None, **_: [("synthesis", "yosys", "Unstart")],
        )
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )
        monkeypatch.setattr(
            "chipcompiler.cli.rendering.progress.should_enable_run_progress",
            lambda *a, **kw: False,
        )

        rc = cli_main.run(
            [
                "run",
                "--project",
                project_dir,
                "--set",
                "cts.skew_bound=0.05",
                "--set",
                f"emir.technology_file_path={tmp_path / 'process.tech'}",
                "--set",
                f"emir.ploc_file_path={tmp_path / 'imported grid' / 'power.ploc'}",
                "--set",
                "pdk.tech=prtech/custom.lef",
            ]
        )
        assert rc == 0

        params = capture["kwargs"]["parameters"]
        assert params["config_overrides"] == {
            "cts": {"skew_bound": "0.05"},
            "emir": {
                "technology_file_path": str(tmp_path / "process.tech"),
                "ploc_file_path": str(tmp_path / "imported grid" / "power.ploc"),
            },
        }
        assert capture["kwargs"]["pdk_overrides"]["tech"].endswith("prtech/custom.lef")

    def test_run_set_rejects_unknown_key(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        rc = cli_main.run(
            [
                "run",
                "--project",
                project_dir,
                "--set",
                "bogus.key=5",
            ]
        )
        assert rc == 1

    def test_run_set_rejects_invalid_value(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        rc = cli_main.run(
            [
                "run",
                "--project",
                project_dir,
                "--set",
                "placement:place.target_density=1.5",
            ]
        )
        assert rc == 1

    def test_run_set_does_not_modify_toml(self, tmp_path, monkeypatch, capsys, create_cli_project):
        from types import SimpleNamespace

        project_dir = create_cli_project()
        toml_path = os.path.join(project_dir, "ecc.toml")
        with open(toml_path) as f:
            original_toml = f.read()

        workspace_obj = SimpleNamespace(name="workspace")

        def fake_create(**kwargs):
            return workspace_obj

        monkeypatch.setattr("chipcompiler.storage.workspace.create_workspace", fake_create)
        monkeypatch.setattr(
            "chipcompiler.engine.EngineFlow",
            type(
                "DummyFlow",
                (),
                {
                    "__init__": lambda self, workspace: None,
                    "has_init": lambda self: False,
                    "add_step": lambda self, **kw: None,
                    "create_step_workspaces": lambda self: None,
                    "run_steps": lambda self: True,
                },
            ),
        )
        monkeypatch.setattr(
            "chipcompiler.rtl2gds.builder.build_rtl2gds_flow",
            lambda *, skip=(), lec_engine=None, **_: [("synthesis", "yosys", "Unstart")],
        )
        monkeypatch.setattr(
            "chipcompiler.cli.project.config._validate_pdk_contents",
            lambda name, root, overrides=None: None,
        )
        monkeypatch.setattr(
            "chipcompiler.cli.rendering.progress.should_enable_run_progress",
            lambda *a, **kw: False,
        )

        cli_main.run(
            [
                "run",
                "--project",
                project_dir,
                "--set",
                "placement:place.target_density=0.65",
            ]
        )

        with open(toml_path) as f:
            current_toml = f.read()
        assert current_toml == original_toml
