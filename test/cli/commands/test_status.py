import json
import os
from pathlib import Path

from chipcompiler.cli import main as cli_main
from test.data.handshake.helpers import answer


class TestStatus:
    def test_status_normalizes_every_rtl2gds_step(
        self, tmp_path, capsys, create_cli_project, create_flow_json, plain_records
    ):
        from chipcompiler.data import DEFAULT_SKIP_STEPS
        from chipcompiler.rtl2gds.builder import build_rtl2gds_flow

        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        flow = build_rtl2gds_flow(skip=DEFAULT_SKIP_STEPS)
        create_flow_json(
            run_dir,
            [
                {"name": step.value, "tool": tool, "state": state.value}
                for step, tool, state in flow
            ],
        )

        rc = cli_main.run(["status", "--plain", "--project", project_dir])

        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert [record["step"] for record in records if "step" in record] == [
            "synthesis",
            "pre_floorplan",
            "macro_placement",
            "post_floorplan",
            "preplace",
            "placement",
            "diff_sizing",
            "cts",
            "legalization",
            "timing_optimization",
            "routing",
            "filler",
            "lvs",
            "drc",
            "antenna_check",
            "post_route_lec",
            "rcx",
            "sta",
            "power_analysis",
            "emir",
            "harden",
        ]

    def test_status_reads_flow_json(self, tmp_path, capsys, create_cli_project, create_flow_json):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir, profile="main")

        rc = cli_main.run(["status", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "[status]" in out
        assert "synthesis" in out
        assert "floorplan" in out

    def test_status_plain(
        self, tmp_path, capsys, create_cli_project, create_flow_json, plain_records
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(run_dir, profile="main")

        rc = cli_main.run(["status", "--project", project_dir, "--plain"])
        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["workspace_id"] == "default"
        assert records[0]["status"] == "success"
        assert "inspect_cmd" in records[0]
        assert "log_cmd" in records[0]
        assert "metrics_cmd" not in records[0]
        step_records = [r for r in records if "step" in r]
        assert len(step_records) == 2
        assert all("log_cmd" in r for r in step_records)
        assert all("metrics_cmd" not in r for r in step_records)

    def test_status_json_is_a_run_summary_followed_by_step_records(
        self, tmp_path, capsys, create_cli_project, create_flow_json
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
                    "checklist_status": {"status": "blocked", "blocked": True},
                },
                {"name": "floorplan", "tool": "ecc", "state": "Success"},
            ],
        )

        rc = cli_main.run(["status", "--json", "--project", project_dir])

        assert rc == 0
        records = json.loads(capsys.readouterr().out)
        assert isinstance(records, list)
        assert records[0]["workspace_id"] == "default"
        assert "step" not in records[0]
        step_records = records[1:]
        assert [record["step"] for record in step_records] == ["synthesis", "floorplan"]
        assert step_records[0]["checklist_status"] == "blocked"
        assert step_records[0]["checklist_blocked"] is True
        assert "checklist_status" not in step_records[1]
        assert "checklist_blocked" not in step_records[1]

    def test_status_says_why_a_step_failed(
        self, tmp_path, capsys, create_cli_project, create_flow_json, plain_records
    ):
        failure = {
            "kind": "input_error",
            "summary": "ERROR: Module `top' not found!",
            "message": "synthesis(yosys) worker reported failure",
            "log": "01_synthesis_yosys/log/synthesis.log",
            "evidence": [{"line": 78, "level": "error", "text": "ERROR: Module `top' not found!"}],
            "code": "synthesis.top_not_found",
            "hint": "design.top is `top`, but the RTL defines no module of that name.",
        }
        project_dir = create_cli_project()
        create_flow_json(
            os.path.join(project_dir, "default"),
            [{"name": "synthesis", "tool": "yosys", "state": "Incomplete", "failure": failure}],
        )

        assert cli_main.run(["status", "--plain", "--project", project_dir]) == 0
        (step,) = [r for r in plain_records(capsys.readouterr().out) if "step" in r]
        assert cli_main.run(["status", "--json", "--project", project_dir]) == 0
        (json_step,) = json.loads(capsys.readouterr().out)[1:]

        why = {
            "failure_kind": "input_error",
            "reason": "ERROR: Module `top' not found!",
            "reason_log": "01_synthesis_yosys/log/synthesis.log:78",
            "failure_code": "synthesis.top_not_found",
            "hint": "design.top is `top`, but the RTL defines no module of that name.",
        }
        assert {key: step.get(key) for key in why} == why
        assert "failure" not in step
        assert {key: json_step.get(key) for key in why} == why
        assert json_step["failure"] == failure

    def test_status_lists_the_notices_of_a_step(
        self, tmp_path, capsys, create_cli_project, create_flow_json, plain_records
    ):
        notice = {"code": "place.target_density_ignored", "message": "placed at 0.511"}
        project_dir = create_cli_project()
        create_flow_json(
            os.path.join(project_dir, "default"),
            [{"name": "placement", "tool": "dreamplace", "state": "Success", "notices": [notice]}],
        )

        assert cli_main.run(["status", "--plain", "--project", project_dir]) == 0
        (step,) = [r for r in plain_records(capsys.readouterr().out) if "step" in r]
        assert cli_main.run(["status", "--json", "--project", project_dir]) == 0
        (json_step,) = json.loads(capsys.readouterr().out)[1:]
        assert cli_main.run(["status", "--project", project_dir]) == 0
        text = capsys.readouterr().out

        assert step["notices"] == '["place.target_density_ignored"]'
        assert "notice_details" not in step
        assert (json_step["notices"], json_step["notice_details"]) == (
            ["place.target_density_ignored"],
            [notice],
        )
        assert "notice: place.target_density_ignored" in text

    def test_status_normalizes_step_names(
        self, tmp_path, capsys, create_cli_project, create_flow_json
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        create_flow_json(
            run_dir,
            [
                {"name": "synthesis", "tool": "yosys", "state": "Success", "runtime": "0:00:18"},
                {
                    "name": "placement",
                    "tool": "dreamplace",
                    "state": "Success",
                    "runtime": "0:01:12",
                },
            ],
        )

        rc = cli_main.run(["status", "--project", project_dir])
        assert rc == 0
        out = capsys.readouterr().out
        assert "synthesis" in out
        assert "placement" in out

    def test_status_missing_run(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()

        rc = cli_main.run(["status", "--project", project_dir])
        assert rc == 1
        out = capsys.readouterr().out
        assert "missing" in out
        assert "ecc run" in out

    def test_status_invalid_flow_json(self, tmp_path, capsys, create_cli_project):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        home = os.path.join(run_dir, "home")
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "flow.json"), "w") as f:
            f.write("not valid json{{{")

        rc = cli_main.run(["status", "--project", project_dir])
        assert rc == 1


class TestCorruptFlowJson:
    """Non-dict flow.json must be reported as corrupt, not missing."""

    def test_array_flow_json_is_corrupt(self, tmp_path, capsys, create_cli_project, plain_records):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        home = os.path.join(run_dir, "home")
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "flow.json"), "w") as f:
            json.dump([], f)

        rc = cli_main.run(["status", "--plain", "--project", project_dir])
        assert rc == 1
        records = plain_records(capsys.readouterr().out)
        assert records[0].get("status") == "corrupt"

    def test_string_flow_json_is_corrupt(self, tmp_path, capsys, create_cli_project, plain_records):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        home = os.path.join(run_dir, "home")
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "flow.json"), "w") as f:
            json.dump("bad", f)

        rc = cli_main.run(["status", "--plain", "--project", project_dir])
        assert rc == 1
        records = plain_records(capsys.readouterr().out)
        assert records[0].get("status") == "corrupt"


class TestRunStatusStates:
    def test_advisory_failure_does_not_override_workspace_completion(
        self, capsys, create_cli_project, create_flow_json, plain_records
    ):
        project_dir = create_cli_project()
        create_flow_json(
            os.path.join(project_dir, "default"),
            [
                {"name": "antenna_check", "tool": "ecc", "state": "Incomplete"},
                {"name": "emir", "tool": "ecc", "state": "Incomplete"},
                {"name": "harden", "tool": "ecc", "state": "Success"},
            ],
        )

        assert cli_main.run(["status", "--plain", "--project", project_dir]) == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["status"] == "success"
        assert [record["status"] for record in records[1:]] == [
            "incomplete",
            "incomplete",
            "success",
        ]

    def test_partial_rerun_progress_is_not_failed(self):
        from chipcompiler.cli.inspection.discovery import get_run_status

        def flow(*states):
            return {"schema_version": 3, "steps": [{"state": state} for state in states]}

        assert get_run_status(flow("Success", "Unstart")) == "partial"
        assert get_run_status(flow("Success")) == "success"
        assert get_run_status(flow("Unstart")) == "unstart"
        assert get_run_status(flow("Success", "Incomplete")) == "failed"
        assert get_run_status(flow("Success", "Ongoing")) == "ongoing"

    def test_status_reports_partial_after_bounded_rerun(
        self, tmp_path, capsys, create_cli_project, create_flow_json, plain_records
    ):
        project_dir = create_cli_project()
        create_flow_json(
            os.path.join(project_dir, "default"),
            [
                {"name": "synthesis", "tool": "yosys", "state": "Success"},
                {"name": "floorplan", "tool": "ecc", "state": "Unstart"},
            ],
        )

        rc = cli_main.run(["status", "--plain", "--project", project_dir])

        assert rc == 0
        records = plain_records(capsys.readouterr().out)
        assert records[0]["status"] == "partial"


def test_status_reports_steps_built_on_a_rerun_upstream_step(
    capsys, create_cli_project, create_flow_json
):
    project_dir = create_cli_project()
    run_dir = os.path.join(project_dir, "default")
    create_flow_json(
        run_dir,
        [
            {"name": name, "tool": "ecc", "state": "Success", "directory": directory}
            for name, directory in (
                ("cts", "01_cts_ecc"),
                ("routing", "02_routing_ecc"),
                ("filler", "03_filler_ecc"),
            )
        ],
    )
    root = Path(run_dir)
    answer(root, "01_cts_ecc", "cts-1")
    answer(root, "02_routing_ecc", "route-1", ("01_cts_ecc", "cts-1"))
    answer(root, "03_filler_ecc", "filler-1", ("02_routing_ecc", "route-1"))
    answer(root, "01_cts_ecc", "cts-2")  # CTS reran on its own

    assert cli_main.run(["status", "--json", "--project", project_dir]) == 0
    records = json.loads(capsys.readouterr().out)

    assert records[0]["rerun_cmd"].startswith("ecc run --from routing")
    assert [
        (record["step"], record.get("stale_from")) for record in records if "step" in record
    ] == [("cts", None), ("routing", ["01_cts_ecc"]), ("filler", ["02_routing_ecc"])]

    assert cli_main.run(["status", "--project", project_dir]) == 0
    assert "stale from: 01_cts_ecc" in capsys.readouterr().out
