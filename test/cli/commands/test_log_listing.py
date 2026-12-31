import json
import os

from chipcompiler.cli import main as cli_main
from chipcompiler.data.step import STEP_TOOLS
from test.flow_fixture import step_fields


class TestLogListingMode:
    """AC-7: ecc log without step lists available logs."""

    def test_listing_shows_logs(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        step_dir = os.path.join(run_dir, "synthesis_yosys", "log")
        os.makedirs(step_dir, exist_ok=True)
        with open(os.path.join(step_dir, "synthesis.log"), "w") as f:
            f.write("content\n")

        rc = cli_main.run(["log", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "synthesis" in out
        assert "ecc log synthesis" in out

    def test_listing_and_reading_lec_logs(
        self, tmp_path, capsys, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        home = os.path.join(run_dir, "home")
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "flow.json"), "w") as f:
            json.dump(
                {
                    "schema_version": 3,
                    "steps": [
                        {
                            "name": "lec@cts",
                            "tool": "kepler_formal",
                            "state": "Success",
                            **step_fields("lec@cts", "kepler_formal"),
                        },
                        {
                            "name": "post_route_lec",
                            "tool": "kepler_formal",
                            "state": "Success",
                            **step_fields("post_route_lec", "kepler_formal"),
                        },
                    ],
                },
                f,
            )
        for name, contents in (
            ("lec@cts", "clock-tree equivalence\n"),
            ("post_route_lec", "post-route equivalence\n"),
        ):
            log_dir = os.path.join(run_dir, f"{name}_kepler_formal", "log")
            os.makedirs(log_dir, exist_ok=True)
            with open(os.path.join(log_dir, f"{name}.log"), "w") as f:
                f.write(contents)

        rc = cli_main.run(["log", "--plain", "--project", project_dir])

        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert [record["step"] for record in records] == ["lec@cts", "post_route_lec"]

        rc = cli_main.run(["log", "post_route_lec", "--plain", "--project", project_dir])

        assert rc == 0
        assert plain_records(capsys.readouterr().out)[0]["line"] == "post-route equivalence"

        rc = cli_main.run(["log", "lec@cts", "--plain", "--project", project_dir])

        assert rc == 0
        assert plain_records(capsys.readouterr().out)[0]["line"] == "clock-tree equivalence"

    def test_listing_no_logs_returns_no_log_status(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir, exist_ok=True)

        rc = cli_main.run(["log", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "no_logs" in out

    def test_listing_plain_records(self, tmp_path, capsys, create_cli_project, plain_records):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        step_dir = os.path.join(run_dir, "synthesis_yosys", "log")
        os.makedirs(step_dir, exist_ok=True)
        with open(os.path.join(step_dir, "synthesis.log"), "w") as f:
            f.write("content\n")

        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        objects = plain_records(capsys.readouterr().out)
        assert any("step" in o for o in objects)

    def test_listing_plain_step_logs(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        step_dir = os.path.join(run_dir, "synthesis_yosys", "log")
        os.makedirs(step_dir, exist_ok=True)
        with open(os.path.join(step_dir, "synthesis.log"), "w") as f:
            f.write("content\n")

        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "step=synthesis" in out
        assert "source=" in out
        assert "inspect_cmd=" in out
        assert "line_no=" not in out

    def test_listing_plain_run_level_logs(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        log_dir = os.path.join(run_dir, "log")
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "flow.log"), "w") as f:
            f.write("log content\n")

        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "log=" in out
        assert "inspect_cmd=" in out
        assert "line_no=" not in out
        assert "kind=" not in out


class TestLogListingFlowOrder:
    """Listing step logs follow flow.json order, not alphabetical."""

    def _setup_steps_with_flow(
        self, tmp_path, create_cli_project, create_flow_json, step_names, extra_dirs=None
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(
            run_dir,
            steps=[{"name": n, "tool": STEP_TOOLS[n], "state": "Success"} for n in step_names],
        )
        all_dirs = list(step_names) + (extra_dirs or [])
        for name in all_dirs:
            tool = STEP_TOOLS[name]
            step_dir = os.path.join(run_dir, f"{name}_{tool}", "log")
            os.makedirs(step_dir, exist_ok=True)
            with open(os.path.join(step_dir, f"{name.lower()}.log"), "w") as f:
                f.write(f"log from {name}\n")
        return project_dir

    def test_steps_follow_flow_json_order(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        plain_records,
    ):
        project_dir = self._setup_steps_with_flow(
            tmp_path,
            create_cli_project,
            create_flow_json,
            ["synthesis", "pre_floorplan", "cts"],
        )
        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        steps = [r.get("step") for r in records if "step" in r]
        assert steps == ["synthesis", "pre_floorplan", "cts"]

    def test_run_level_logs_before_step_logs(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        plain_records,
    ):
        project_dir = self._setup_steps_with_flow(
            tmp_path,
            create_cli_project,
            create_flow_json,
            ["synthesis", "cts"],
        )
        run_dir = os.path.join(project_dir, "default")
        log_dir = os.path.join(run_dir, "log")
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "flow.log"), "w") as f:
            f.write("run-level log\n")
        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        run_indices = [i for i, r in enumerate(records) if "log" in r and "step" not in r]
        step_indices = [i for i, r in enumerate(records) if "step" in r]
        assert run_indices, "expected at least one run-level record"
        assert step_indices, "expected at least one step record"
        assert max(run_indices) < min(step_indices)

    def test_extra_steps_after_flow_steps(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        plain_records,
    ):
        project_dir = self._setup_steps_with_flow(
            tmp_path,
            create_cli_project,
            create_flow_json,
            ["synthesis", "cts"],
            extra_dirs=["pre_floorplan"],
        )
        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        steps = [r.get("step") for r in records if "step" in r]
        synth_idx = steps.index("synthesis")
        cts_idx = steps.index("cts")
        fp_idx = steps.index("pre_floorplan")
        assert synth_idx < cts_idx
        assert cts_idx < fp_idx

    def test_extra_steps_sorted_alphabetically(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        plain_records,
    ):
        project_dir = self._setup_steps_with_flow(
            tmp_path,
            create_cli_project,
            create_flow_json,
            ["synthesis"],
            extra_dirs=["pre_floorplan", "cts"],
        )
        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        steps = [r.get("step") for r in records if "step" in r]
        extras = [s for s in steps if s != "synthesis"]
        assert extras == sorted(extras)

    def test_missing_flow_json_falls_back_to_alphabetical(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir, exist_ok=True)
        for name in ["cts_placeopt", "pre_floorplan_ecc", "synthesis_yosys"]:
            step_dir = os.path.join(run_dir, name, "log")
            os.makedirs(step_dir, exist_ok=True)
            with open(os.path.join(step_dir, "test.log"), "w") as f:
                f.write("content\n")
        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        steps = [r.get("step") for r in records if "step" in r]
        assert steps == sorted(steps)

    def test_corrupt_flow_json_falls_back_to_alphabetical(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        plain_records,
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        home = os.path.join(run_dir, "home")
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "flow.json"), "w") as f:
            f.write("not valid json{{{")
        for name in ["cts_placeopt", "pre_floorplan_ecc", "synthesis_yosys"]:
            step_dir = os.path.join(run_dir, name, "log")
            os.makedirs(step_dir, exist_ok=True)
            with open(os.path.join(step_dir, "test.log"), "w") as f:
                f.write("content\n")
        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        steps = [r.get("step") for r in records if "step" in r]
        assert steps == sorted(steps)


class TestLogListingTailPreview:
    """Tail preview shows up to 10 lines in default pretty text mode."""

    def test_listing_shows_tail_lines(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        step_dir = os.path.join(run_dir, "synthesis_yosys", "log")
        os.makedirs(step_dir, exist_ok=True)
        log_path = os.path.join(step_dir, "synthesis.log")
        lines = [f"log line {i}" for i in range(15)]
        with open(log_path, "w") as f:
            f.write("\n".join(lines) + "\n")
        rc = cli_main.run(["log", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "log line 14" in out
        assert "tail:" in out

    def test_listing_tail_max_10_lines(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        step_dir = os.path.join(run_dir, "synthesis_yosys", "log")
        os.makedirs(step_dir, exist_ok=True)
        log_path = os.path.join(step_dir, "synthesis.log")
        lines = [f"line {i}" for i in range(20)]
        with open(log_path, "w") as f:
            f.write("\n".join(lines) + "\n")
        rc = cli_main.run(["log", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        output_lines = out.split("\n")
        tail_header_idx = next(
            index for index, line in enumerate(output_lines) if line.strip() == "tail:"
        )
        tail_content = [
            line
            for line in output_lines[tail_header_idx + 1 :]
            if line.startswith("      ") and "inspect:" not in line
        ]
        assert len(tail_content) == 10

    def test_empty_log_no_tail_block(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        step_dir = os.path.join(run_dir, "synthesis_yosys", "log")
        os.makedirs(step_dir, exist_ok=True)
        log_path = os.path.join(step_dir, "synthesis.log")
        with open(log_path, "w") as f:
            f.write("")
        rc = cli_main.run(["log", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "tail:" not in out
        assert "inspect:" in out

    def test_inspect_visible_below_tail(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        step_dir = os.path.join(run_dir, "synthesis_yosys", "log")
        os.makedirs(step_dir, exist_ok=True)
        log_path = os.path.join(step_dir, "synthesis.log")
        with open(log_path, "w") as f:
            f.write("content line\n")
        rc = cli_main.run(["log", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        tail_pos = out.find("tail:")
        inspect_pos = out.find("inspect:")
        assert tail_pos < inspect_pos


class TestLogListingMachineModeNoTail:
    """Machine modes must not include tail data."""

    def test_plain_no_tail(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        step_dir = os.path.join(run_dir, "synthesis_yosys", "log")
        os.makedirs(step_dir, exist_ok=True)
        with open(os.path.join(step_dir, "synthesis.log"), "w") as f:
            f.write("line 1\nline 2\nline 3\n")
        rc = cli_main.run(["log", "--plain", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "tail=" not in out
