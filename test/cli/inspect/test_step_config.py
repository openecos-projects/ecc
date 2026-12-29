import json
import os
import shlex

from chipcompiler.cli import main as cli_main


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

        assert rc == 23
        (status,) = plain_records(capsys.readouterr().out)
        assert status["code"] == "contract.workspace_schema_incompatible"
        assert "home/flow.json is unreadable or corrupt" in status["message"]
        assert (outside / "home/flow.json").read_text() == "{not-json"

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
