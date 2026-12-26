import json
import os
import shlex

from chipcompiler.cli import main as cli_main


class TestConfigResolved:
    def test_config_resolved_project(
        self, tmp_path, capsys, monkeypatch, create_cli_project, mock_pdk_validation
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()

        rc = cli_main.run(["config", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "design.name" in out
        assert "project:" in out
        assert "pdk.name" in out
        assert "run_dir" in out

    def test_config_resolved_default_run_dir_value(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        mock_pdk_validation,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()

        rc = cli_main.run(["config", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        run_item = next(i for i in records if i["config"] == "run_dir")
        assert run_item["value"] == "default"

    def test_config_resolved_pdk_root_from_env(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        mock_pdk_validation,
        plain_records,
    ):
        mock_pdk_validation()
        pdk_root = tmp_path / "ics55_env"
        pdk_root.mkdir()
        (pdk_root / "VERSION").write_text("ics55-v2\n")
        monkeypatch.setenv("ECC_PDK_ROOT", str(pdk_root))

        project_dir = create_cli_project(pdk_root="")

        rc = cli_main.run(["config", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        pdk_item = next(i for i in records if i["config"] == "pdk.root")
        assert pdk_item["source"] == "env"

    def test_config_resolved_workspace(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        mock_pdk_validation,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()

        rc = cli_main.run(
            [
                "config",
                "--workspace",
                "sweep_004",
                "--plain",
                "--project",
                project_dir,
            ]
        )
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        run_item = next(i for i in records if i["config"] == "run_dir")
        assert run_item["value"] == "sweep_004"

    def test_config_missing_config(self, tmp_path, capsys):
        project_dir = tmp_path / "empty_project"
        project_dir.mkdir()

        rc = cli_main.run(["config", "--project", str(project_dir)])
        assert rc == 1

    def test_config_missing_config_plain_has_kind_error(self, tmp_path, capsys, plain_records):
        project_dir = tmp_path / "empty_project"
        project_dir.mkdir()

        rc = cli_main.run(["config", "--project", str(project_dir), "--plain"])
        assert rc == 1
        records = plain_records(capsys.readouterr().out)
        record = records[0]
        assert record["kind"] == "error"
        assert record["error"] == "missing_config"

    def test_config_missing_config_text_has_kind_error(self, tmp_path, capsys):
        project_dir = tmp_path / "empty_project"
        project_dir.mkdir()

        rc = cli_main.run(["config", "--project", str(project_dir)])
        assert rc == 1
        out = capsys.readouterr().out
        assert "[error]" in out
        assert "missing_config" in out
        assert "ecc check" in out
        assert str(project_dir) in out


class TestConfigStepResolved:
    def test_config_accepts_extended_rtl2gds_step_token(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(
            run_dir,
            [
                {
                    "name": "timing_optimization",
                    "tool": "sizer",
                    "state": "Unstart",
                }
            ],
        )

        rc = cli_main.run(["config", "timing_optimization", "--plain", "--project", project_dir])

        assert rc == 0
        assert plain_records(capsys.readouterr().out) == [
            {"step": "timing_optimization", "config_status": "none"}
        ]

    def test_config_step_lists_files(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_workspace_config,
        mock_pdk_validation,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir)
        create_step_dir(run_dir, "cts", "ecc", subdirs=["output"])
        create_workspace_config(
            run_dir,
            {
                "db_ecc.json": "{}",
                "cts_ecc.json": "{}",
            },
        )

        rc = cli_main.run(["config", "cts", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "step:" in out or "cts" in out
        assert "step:" in out or "step:" in out
        assert "default/config/db_ecc.json" in out
        assert "cts_ecc.json" in out

    def test_config_step_plain_records(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_workspace_config,
        mock_pdk_validation,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir)
        create_step_dir(run_dir, "cts", "ecc", subdirs=["output"])
        create_workspace_config(
            run_dir,
            {
                "db_ecc.json": "{}",
                "cts_ecc.json": "{}",
            },
        )

        rc = cli_main.run(["config", "cts", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert all(item["scope"] == "step" for item in records)
        assert all(item["step"] == "cts" for item in records)
        assert all(item["source"] == "workspace_config" for item in records)
        assert [item["path"] for item in records] == [
            "default/config/db_ecc.json",
            "default/config/cts_ecc.json",
        ]

    def test_config_step_workspace_records_inspect_with_config_command(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_cts_workspace_config,
        mock_pdk_validation,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir)
        create_step_dir(run_dir, "cts", "ecc", subdirs=["output"])
        create_cts_workspace_config(run_dir)

        rc = cli_main.run(["config", "cts", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert all(
            item["inspect"] == f"ecc config cts --project {project_dir} --workspace default"
            for item in records
        )

    def test_config_step_unknown_step(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir, exist_ok=True)

        rc = cli_main.run(["config", "nonexistent", "--project", project_dir])
        assert rc == 1

    def test_config_step_corrupt_flow_json_plain_has_error_code(
        self, tmp_path, capsys, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        home = os.path.join(project_dir, "default", "home")
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "flow.json"), "w") as f:
            f.write("{not-json")

        rc = cli_main.run(["config", "place", "--plain", "--project", project_dir])

        assert rc == 1
        records = plain_records(capsys.readouterr().out)
        assert len(records) == 1
        assert records[0]["kind"] == "error"
        assert records[0]["error"] == "invalid_flow_json"
        assert "status" not in records[0]
        assert records[0]["inspect"] == f"ecc status --project {project_dir} --workspace default"

    def test_config_step_corrupt_flow_json_json_has_error_code(
        self, tmp_path, capsys, create_cli_project
    ):
        project_dir = create_cli_project()
        home = os.path.join(project_dir, "default", "home")
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "flow.json"), "w") as f:
            f.write("[]")

        rc = cli_main.run(["config", "place", "--json", "--project", project_dir])

        assert rc == 1
        records = json.loads(capsys.readouterr().out)
        assert [record.get("error") for record in records] == ["invalid_flow_json"]
        assert "status" not in records[0]

    def test_config_step_corrupt_flow_json_text_shows_the_code(
        self, tmp_path, capsys, create_cli_project
    ):
        project_dir = create_cli_project()
        home = os.path.join(project_dir, "default", "home")
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "flow.json"), "w") as f:
            f.write("{not-json")

        rc = cli_main.run(["config", "place", "--project", project_dir])

        assert rc == 1
        out = capsys.readouterr().out
        assert "invalid_flow_json" in out
        assert "status:" not in out

    def test_config_step_corrupt_flow_json_hint_keeps_an_absolute_selector(
        self, tmp_path, capsys, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        outside = tmp_path / "outside"
        (outside / "home").mkdir(parents=True)
        (outside / "home" / "flow.json").write_text("{not-json")

        rc = cli_main.run(
            ["config", "place", "--plain", "--project", project_dir, "--workspace", str(outside)]
        )

        assert rc == 1
        (record,) = plain_records(capsys.readouterr().out)
        assert record["error"] == "invalid_flow_json"
        assert record["inspect"] == f"ecc status --project {project_dir} --workspace {outside}"

        # Following the hint looks at the external workspace, not <project>/outside.
        rc = cli_main.run([*shlex.split(record["inspect"])[1:], "--plain"])

        assert rc == 1
        (status,) = plain_records(capsys.readouterr().out)
        assert status["status"] == "corrupt"
        assert status["workspace"] == str(outside)

    def test_config_step_no_config_files(
        self, tmp_path, capsys, create_cli_project, create_flow_json, create_step_dir
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir)
        create_step_dir(run_dir, "cts", "ecc", subdirs=["output"])

        rc = cli_main.run(["config", "cts", "--project", project_dir])
        assert rc == 0

    def test_config_dreamplace_legalization_uses_dreamplace_config(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_dreamplace_workspace_config,
        mock_pdk_validation,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(
            run_dir,
            [
                {
                    "name": "legalization",
                    "tool": "dreamplace",
                    "state": "Success",
                    "runtime": "0:00:04",
                },
            ],
        )
        create_step_dir(run_dir, "legalization", "dreamplace", subdirs=["output"])
        create_dreamplace_workspace_config(run_dir)

        rc = cli_main.run(["config", "legalization", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert [item["path"] for item in records] == [
            "default/config/dreamplace_ecc.json",
        ]
        assert records[0]["source"] == "workspace_config"

    def test_config_sizer_timing_opt_uses_sizer_db_and_dreamplace_configs(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_workspace_config,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(
            run_dir,
            [
                {
                    "name": "timing_optimization",
                    "tool": "sizer",
                    "state": "Success",
                    "runtime": "0:00:04",
                },
            ],
        )
        create_step_dir(run_dir, "timing_optimization", "sizer", subdirs=["output"])
        create_workspace_config(
            run_dir,
            {
                "db_ecc.json": "{}",
                "sizer_ecc.json": "{}",
                "dreamplace_ecc.json": "{}",
            },
        )

        rc = cli_main.run(["config", "timing_optimization", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert [item["path"] for item in records] == [
            "default/config/db_ecc.json",
            "default/config/sizer_ecc.json",
            "default/config/dreamplace_ecc.json",
        ]
        assert all(item["source"] == "workspace_config" for item in records)
        assert all(item["step"] == "timing_optimization" for item in records)

    def test_config_cli_tokens_use_internal_flow_step_names(
        self,
        capsys,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_ecc_workspace_config,
        plain_records,
    ):
        cases = [
            ("placement", "placement", None),
            ("routing", "routing", "routing_ecc.json"),
        ]
        for step_name, step_token, step_config in cases:
            project_dir = create_cli_project(name=f"gcd_{step_token}")
            run_dir = os.path.join(project_dir, "default")
            create_flow_json(
                run_dir,
                [
                    {
                        "name": step_name,
                        "tool": "ecc",
                        "state": "Success",
                        "runtime": "0:00:04",
                    },
                ],
            )
            create_step_dir(run_dir, step_name, "ecc", subdirs=["output"])
            create_ecc_workspace_config(run_dir, step_config or "filler_ecc.json")

            rc = cli_main.run(["config", step_token, "--plain", "--project", project_dir])
            assert rc == 0
            records = plain_records(capsys.readouterr().out)
            expected = [
                "default/config/db_ecc.json",
            ]
            if step_config:
                expected.append(f"default/config/{step_config}")
            assert [item["path"] for item in records] == expected
            assert all(item["step"] == step_token for item in records)

    def test_config_sta_uses_rcx_and_sta_workspace_configs(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_workspace_config,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(
            run_dir,
            [
                {
                    "name": "sta",
                    "tool": "ecc",
                    "state": "Success",
                    "runtime": "0:00:04",
                },
            ],
        )
        create_step_dir(run_dir, "sta", "ecc", subdirs=["output"])
        create_workspace_config(
            run_dir,
            {
                "db_ecc.json": "{}",
                "rcx_ecc.json": "{}",
                "sta_ecc.json": "{}",
            },
        )

        rc = cli_main.run(["config", "sta", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert [item["path"] for item in records] == [
            "default/config/db_ecc.json",
            "default/config/rcx_ecc.json",
            "default/config/sta_ecc.json",
        ]
        assert all(item["source"] == "workspace_config" for item in records)

    def test_config_yosys_synthesis_reports_the_db_config_it_reads(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_workspace_config,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(
            run_dir,
            [
                {
                    "name": "synthesis",
                    "tool": "yosys",
                    "state": "Success",
                    "runtime": "0:00:05",
                },
            ],
        )
        create_step_dir(run_dir, "synthesis", "yosys", subdirs=["output"])
        create_workspace_config(run_dir, {"db_ecc.json": "{}"})

        rc = cli_main.run(["config", "synthesis", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert [(record["source"], os.path.basename(record["path"])) for record in records] == [
            ("workspace_config", "db_ecc.json")
        ]


class TestEmptyStepConfigSentinel:
    def test_step_no_config_emits_sentinel_text(
        self, tmp_path, capsys, create_cli_project, create_flow_json, create_step_dir
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir)
        create_step_dir(run_dir, "cts", "ecc", subdirs=["output"])

        rc = cli_main.run(["config", "cts", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "cts" in out
        assert "No configuration" in out
        assert "artifacts:" not in out
        assert "ecc artifacts" not in out

    def test_step_no_config_emits_sentinel_json(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir)
        create_step_dir(run_dir, "cts", "ecc", subdirs=["output"])

        rc = cli_main.run(["config", "cts", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["step"] == "cts"
        assert records[0]["config_status"] == "none"
        assert "artifacts" not in records[0]


class TestDirectoryOnlyStepConfig:
    def test_dir_only_step_config_infers_tool_from_step_dir(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_cts_workspace_config,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(
            run_dir,
            [
                {"name": "synthesis", "tool": "yosys", "state": "Success", "runtime": "0:00:05"},
            ],
        )
        create_step_dir(run_dir, "cts", "placeopt", subdirs=["output"])
        create_cts_workspace_config(run_dir)

        rc = cli_main.run(["config", "cts", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert [item["path"] for item in records] == [
            "default/config/db_ecc.json",
            "default/config/cts_ecc.json",
        ]

    def test_dir_only_routing_uses_internal_step_directory_prefix(
        self,
        capsys,
        create_cli_project,
        create_flow_json,
        create_step_dir,
        create_ecc_workspace_config,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(
            run_dir,
            [
                {"name": "synthesis", "tool": "yosys", "state": "Success", "runtime": "0:00:05"},
            ],
        )
        create_step_dir(run_dir, "routing", "placeopt", subdirs=["output"])
        create_ecc_workspace_config(run_dir, "routing_ecc.json")

        rc = cli_main.run(["config", "routing", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert [item["path"] for item in records] == [
            "default/config/db_ecc.json",
            "default/config/routing_ecc.json",
        ]


class TestAbsoluteWorkspaceSelector:
    def test_absolute_workspace_selector_resolves_external_path(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        mock_pdk_validation,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        external_run = tmp_path / "external_run"

        rc = cli_main.run(
            [
                "config",
                "--workspace",
                str(external_run),
                "--plain",
                "--project",
                project_dir,
            ]
        )
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        run_dir = next(record for record in records if record.get("config") == "run_dir")
        assert run_dir["value"] == str(external_run.resolve())
        assert run_dir["resolved"] == str(external_run.resolve())


class TestConfigTextUsesItemInspectCmd:
    def test_run_dir_text_uses_status_command(
        self, tmp_path, capsys, monkeypatch, create_cli_project, mock_pdk_validation
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()

        rc = cli_main.run(["config", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "run_dir" in out
        assert "ecc status" in out


class TestConfigJsonDisclosure:
    def test_project_config_json_has_inspect_cmd(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        create_cli_project,
        mock_pdk_validation,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()

        rc = cli_main.run(["config", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        for item in records:
            assert "inspect" in item, f"Missing inspect in item: {item['config']}"


class TestIsolatedConfigValidation:
    @staticmethod
    def _valid_toml(tmp_path, **overrides):
        pdk_dir = tmp_path / "pdk"
        pdk_dir.mkdir(exist_ok=True)
        (pdk_dir / "VERSION").write_text("ics55-v2\n")
        rtl_dir = tmp_path / "rtl"
        rtl_dir.mkdir(exist_ok=True)
        (rtl_dir / "gcd.v").write_text("module gcd; endmodule")
        defaults = {
            "name": "gcd",
            "top": "gcd",
            "rtl": '["rtl/gcd.v"]',
            "clock_port": "clk",
            "frequency_mhz": "100.0",
            "pdk_name": "ics55",
            "pdk_root": str(pdk_dir),
            "flow_preset": "rtl2gds",
            "flow_run": "default",
        }
        defaults.update(overrides)
        return f'''[design]
name = "{defaults["name"]}"
top = "{defaults["top"]}"
rtl = {defaults["rtl"]}
clock_port = "{defaults["clock_port"]}"
frequency_mhz = {defaults["frequency_mhz"]}

[pdk]
name = "{defaults["pdk_name"]}"
root = "{defaults["pdk_root"]}"

[flow]
preset = "{defaults["flow_preset"]}"
run = "{defaults["flow_run"]}"
'''

    def test_named_flow_run_rejected(self, tmp_path, capsys, monkeypatch, mock_pdk_validation):
        mock_pdk_validation()
        project_dir = tmp_path / "named_run"
        project_dir.mkdir()
        toml = self._valid_toml(tmp_path, flow_run="custom", rtl=f'["{tmp_path}/rtl/gcd.v"]')
        (project_dir / "ecc.toml").write_text(toml)
        rc = cli_main.run(["config", "--project", str(project_dir)])
        assert rc == 1
        assert "invalid_config" in capsys.readouterr().out

    def test_invalid_flow_run_rejected(
        self, tmp_path, capsys, monkeypatch, mock_pdk_validation, plain_records
    ):
        mock_pdk_validation()
        project_dir = tmp_path / "bad_run"
        project_dir.mkdir()
        toml = self._valid_toml(tmp_path, flow_run="")
        (project_dir / "ecc.toml").write_text(toml)
        rc = cli_main.run(["config", "--project", str(project_dir)])
        assert rc == 1
        assert "invalid_config" in capsys.readouterr().out

        rc = cli_main.run(["check", "--plain", "--project", str(project_dir)])
        assert rc == 1
        records = plain_records(capsys.readouterr().out)
        reasons = [record.get("reason", "") for record in records]
        assert any("[flow].run is not supported" in reason for reason in reasons)

    def test_empty_clock_port_rejected(self, tmp_path, capsys, monkeypatch, mock_pdk_validation):
        mock_pdk_validation()
        project_dir = tmp_path / "bad_clock"
        project_dir.mkdir()
        toml = self._valid_toml(tmp_path, clock_port="")
        (project_dir / "ecc.toml").write_text(toml)
        rc = cli_main.run(["config", "--project", str(project_dir)])
        assert rc == 1

    def test_zero_frequency_rejected(self, tmp_path, capsys, monkeypatch, mock_pdk_validation):
        mock_pdk_validation()
        project_dir = tmp_path / "bad_freq"
        project_dir.mkdir()
        toml = self._valid_toml(tmp_path, frequency_mhz="0")
        (project_dir / "ecc.toml").write_text(toml)
        rc = cli_main.run(["config", "--project", str(project_dir)])
        assert rc == 1

    def test_empty_rtl_rejected(self, tmp_path, capsys, monkeypatch, mock_pdk_validation):
        mock_pdk_validation()
        project_dir = tmp_path / "bad_rtl"
        project_dir.mkdir()
        toml = self._valid_toml(tmp_path, rtl="[]")
        (project_dir / "ecc.toml").write_text(toml)
        rc = cli_main.run(["config", "--project", str(project_dir)])
        assert rc == 1


class TestRtlPathResolution:
    def test_absolute_rtl_resolved_correctly(
        self,
        tmp_path,
        capsys,
        monkeypatch,
        mock_pdk_validation,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        rtl_dir = tmp_path / "external_rtl"
        rtl_dir.mkdir()
        (rtl_dir / "gcd.v").write_text("module gcd; endmodule")
        (project_dir / "ecc.toml").write_text(f'''[design]
name = "gcd"
top = "gcd"
rtl = ["{rtl_dir / "gcd.v"}"]
clock_port = "clk"
frequency_mhz = 100.0

[pdk]
name = "ics55"
root = "{tmp_path / "pdk"}"

[flow]
preset = "rtl2gds"
''')
        (tmp_path / "pdk").mkdir(exist_ok=True)
        ((tmp_path / "pdk") / "VERSION").write_text("ics55-v2\n")
        rc = cli_main.run(["config", "--plain", "--project", str(project_dir)])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        rtl_item = next(i for i in records if i["config"] == "design.rtl.0")
        assert rtl_item["resolved"] == str(rtl_dir / "gcd.v")


def test_config_resolved_pdk_overrides_present(
    tmp_path,
    capsys,
    monkeypatch,
    create_cli_project,
    mock_pdk_validation,
    plain_records,
):
    mock_pdk_validation()
    project_dir = create_cli_project()
    toml_path = os.path.join(project_dir, "ecc.toml")
    with open(toml_path, "a") as f:
        f.write('\n[pdk.overrides]\ndont_use = ["ICG*", "DFFSRQX*"]\n')

    rc = cli_main.run(["config", "--plain", "--project", project_dir])
    assert rc == 0
    records = plain_records(capsys.readouterr().out)
    keys = [item["config"] for item in records]
    assert "pdk.overrides" in keys
    overrides_item = next(i for i in records if i["config"] == "pdk.overrides")
    assert overrides_item["value"] == '{"dont_use": ["ICG*", "DFFSRQX*"]}'


def test_config_resolved_pdk_overrides_absent(
    tmp_path,
    capsys,
    monkeypatch,
    create_cli_project,
    mock_pdk_validation,
    plain_records,
):
    mock_pdk_validation()
    project_dir = create_cli_project()

    rc = cli_main.run(["config", "--plain", "--project", project_dir])
    assert rc == 0
    records = plain_records(capsys.readouterr().out)
    keys = [item["config"] for item in records]
    assert "pdk.overrides" not in keys

    def test_config_resolved_renders_manifest_only_project(self, tmp_path, capsys, plain_records):
        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        (project_dir / "rtl").mkdir()
        (project_dir / "rtl" / "gcd.v").write_text("module gcd; endmodule\n")
        manifest = {
            "schema_version": 1,
            "design_name": "gcd",
            "root_path": str(project_dir),
            "base_design": {
                "pdk": "ics55",
                "pdk_root": str(tmp_path / "pdk"),
                "top_module": "gcd",
                "clock": "clk",
                "rtl_list": ["rtl/gcd.v"],
                "frequency_mhz": 100,
            },
            "workspaces": [
                {
                    "workspace_id": "default",
                    "workspace_path": str(project_dir / "default"),
                    "status": "not_started",
                }
            ],
        }
        (project_dir / "project.json").write_text(json.dumps(manifest))

        rc = cli_main.run(["config", "--project", str(project_dir), "--plain"])

        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        by_key = {r.get("key"): r for r in records if r.get("kind") == "config"}
        assert by_key["design.top"]["resolved"] == "gcd"
        assert by_key["design.top"]["source"] == "project.json"
        assert by_key["pdk.name"]["resolved"] == "ics55"


def test_config_renders_step_scoped_params_per_step(
    tmp_path,
    capsys,
    create_cli_project,
    mock_pdk_validation,
    plain_records,
):
    mock_pdk_validation()
    project_dir = create_cli_project()
    with open(os.path.join(project_dir, "ecc.toml"), "a") as f:
        f.write("\n[params.step.placement.place]\ntarget_density = 0.7\n")

    rc = cli_main.run(["config", "--plain", "--project", project_dir])
    assert rc == 0
    params = [
        item
        for item in plain_records(capsys.readouterr().out)
        if item.get("param", item.get("config", "")).split(":")[-1].startswith("place.")
    ]
    keys = [item.get("param", item.get("config")) for item in params]
    assert "place.target_density" not in keys
    density = next(i for i in params if "placement:place.target_density" in i.values())
    assert (density["value"], density["source"]) == ("0.7", "ecc.toml")

    for item in params:
        command = item["inspect"].split()
        assert command[:3] == ["ecc", "param", "show"], item
        assert ":" in command[3], item
        assert cli_main.run(command[1:]) == 0, item
        capsys.readouterr()
