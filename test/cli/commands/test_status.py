import json
import os
import shlex
from pathlib import Path

import pytest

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
            "placement",
            "cts",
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
            [{"name": "placement", "tool": "placeopt", "state": "Success", "notices": [notice]}],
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
                    "tool": "placeopt",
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
        assert rc == 23
        output = capsys.readouterr().out
        assert "contract.workspace_schema_incompatible" in output
        assert "home/flow.json is unreadable or corrupt" in output


class TestCorruptFlowJson:
    @pytest.mark.parametrize("payload", [[], "bad"], ids=["array", "string"])
    def test_non_object_is_incompatible(self, capsys, create_cli_project, plain_records, payload):
        project_dir = create_cli_project()
        home = Path(project_dir, "default/home")
        home.mkdir(parents=True)
        flow = home / "flow.json"
        contents = json.dumps(payload)
        flow.write_text(contents)

        assert cli_main.run(["status", "--plain", "--project", project_dir]) == 23
        (record,) = plain_records(capsys.readouterr().out)
        assert record["kind"] == "error"
        assert record["code"] == "contract.workspace_schema_incompatible"
        assert record["message"] == "Workspace home/flow.json must be a JSON object."
        assert flow.read_text() == contents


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


@pytest.mark.parametrize("host,run_state", [("local", "running"), ("other", "running_remote")])
def test_registered_run_before_first_ledger(
    tmp_path, manifest_stubs, runtime_entry, capsys, host, run_state
):
    entry = runtime_entry(tmp_path, "trial", host=host)
    manifest_stubs.write(
        tmp_path, [manifest_stubs.entry(tmp_path, "trial")], runtime_processes={"trial": entry}
    )
    args = ["status", "--project", str(tmp_path)]
    assert cli_main.run([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [
        {
            "workspace_id": "trial",
            "workspace": str(tmp_path / "trial"),
            "status": "running",
            "run_state": run_state,
            "flow_state": "missing",
            "run_id": entry["run_id"],
            "pid": 42,
            **({"host_id": host} if host != "local" else {}),
            "inspect_cmd": f"ecc status --project {tmp_path} --workspace trial",
            "log_cmd": f"ecc log --project {tmp_path} --workspace trial",
        }
    ]
    assert cli_main.run(args) == 0
    assert f"run state: {run_state}\n  pid: 42" in capsys.readouterr().out


@pytest.mark.parametrize("registered", [True, False])
def test_status_reconcile_command_converges(
    tmp_path, manifest_stubs, runtime_entry, create_flow_json, capsys, registered
):
    project = tmp_path / "managed project"
    entry = runtime_entry(project, "trial", live=False)
    manifest_stubs.write(
        project,
        [manifest_stubs.entry(project, "trial")],
        runtime_processes={"trial": entry} if registered else {},
    )
    run_id = entry["run_id"]
    create_flow_json(
        project / "trial",
        [
            {
                "name": "routing",
                "tool": "placeopt",
                "state": "Ongoing",
                "info": {"execution": {"schema_version": 1, "run_id": run_id}},
            }
        ],
    )
    args = ["status", "--project", str(project)]
    assert cli_main.run([*args, "--json"]) == 0
    summary, step = json.loads(capsys.readouterr().out)
    assert (summary["status"], summary["run_state"], summary["flow_state"], step["status"]) == (
        "orphaned",
        "orphaned",
        "ongoing",
        "ongoing",
    )
    assert summary["run_id"] == run_id
    assert summary["orphan_reason"] == (
        "stale_local_process" if registered else "unregistered_ongoing_flow"
    )
    reconcile = shlex.split(summary["reconcile_cmd"])
    assert reconcile == [
        "ecc",
        "process",
        "reconcile",
        "--project",
        str(project),
        "--workspace",
        "trial",
        *(["--run-id", run_id] if registered else []),
    ]
    assert cli_main.run(args) == 0
    assert capsys.readouterr().out.count(summary["reconcile_cmd"]) == 1
    assert cli_main.run(reconcile[1:]) == 0
    capsys.readouterr()
    assert cli_main.run([*args, "--json"]) == 0
    summary, step = json.loads(capsys.readouterr().out)
    assert (summary["status"], summary["run_state"], summary["flow_state"], step["status"]) == (
        "failed",
        "idle",
        "failed",
        "incomplete",
    )
    assert "reconcile_cmd" not in summary
    assert not json.loads((project / "project.json").read_text())["runtime_processes"]


@pytest.mark.parametrize("flow", ["missing", "corrupt", "success"])
@pytest.mark.parametrize("run_state", ["idle", "running", "orphaned", "invalid_runtime"])
def test_archived_status_preserves_runtime_and_availability(
    tmp_path, manifest_stubs, runtime_entry, create_flow_json, capsys, flow, run_state
):
    registry = {}
    if run_state == "invalid_runtime":
        registry["old"] = None
    elif run_state != "idle":
        registry["old"] = runtime_entry(tmp_path, "old", live=run_state == "running")
    manifest_stubs.write(
        tmp_path, [manifest_stubs.entry(tmp_path, "old", "archived")], runtime_processes=registry
    )
    if flow != "missing":
        create_flow_json(tmp_path / "old", profile="main")
        if flow == "corrupt":
            (tmp_path / "old/home/flow.json").write_text("{")
    args = ["status", "--project", str(tmp_path), "--workspace", "old"]
    rc = 0 if flow == "success" or (flow == "missing" and run_state == "running") else 1
    assert cli_main.run([*args, "--json"]) == rc
    summary, *steps = json.loads(capsys.readouterr().out)
    expected = {"idle": flow, "running": "running"}.get(run_state, "orphaned")
    assert (
        summary["status"],
        summary["flow_state"],
        summary["run_state"],
        summary["archived"],
    ) == (expected, flow, run_state, True)
    assert bool(steps) == (flow == "success")
    assert ("start_cmd" in summary) == (expected == "missing")
    assert ("inspect_cmd" in summary and "log_cmd" in summary) == (expected != "missing")
    assert ("reconcile_cmd" in summary) == (run_state == "orphaned" and flow == "success")
    assert cli_main.run(args) == rc
    text = capsys.readouterr().out
    assert "archived: true" in text and f"run state: {run_state}" in text
    if run_state == "invalid_runtime":
        assert f"runtime issue: {summary['runtime_issue']}" in text


@pytest.mark.parametrize("error", ["manifest_invalid", "workspace_not_declared"])
def test_status_never_falls_back_to_an_undeclared_ledger(
    tmp_path, manifest_stubs, create_flow_json, capsys, error
):
    manifest_stubs.write(tmp_path, [])
    if error == "manifest_invalid":
        (tmp_path / "project.json").write_text("{")
    create_flow_json(tmp_path / "default", profile="main")
    assert (
        cli_main.run(["status", "--project", str(tmp_path), "--workspace", "default", "--json"])
        == 1
    )
    assert json.loads(capsys.readouterr().out)[0]["error"] == error


@pytest.mark.parametrize("error", ["manifest_invalid", "workspace_not_declared"])
def test_status_rechecks_the_declaration_after_context_resolution(
    tmp_path, manifest_stubs, create_flow_json, error
):
    from chipcompiler.cli.command_handlers.inspect import status
    from chipcompiler.cli.core.inputs import StatusInput, output_options, project_options
    from chipcompiler.cli.core.invocation import build_context

    manifest_stubs.write(tmp_path, [manifest_stubs.entry(tmp_path, "trial")])
    create_flow_json(tmp_path / "trial", profile="main")
    command = StatusInput(output_options(), project_options(str(tmp_path)), "trial")
    ctx = build_context(command)
    if error == "manifest_invalid":
        (tmp_path / "project.json").write_text("{")
    else:
        manifest_stubs.write(tmp_path, [])
    result = status(command, ctx)
    assert (result.exit_code, result.records[0]["error"]) == (1, error)


def test_status_reconciles_stale_registration_before_first_ledger(
    tmp_path, manifest_stubs, runtime_entry, capsys
):
    entry = runtime_entry(tmp_path, "trial", live=False)
    manifest_stubs.write(
        tmp_path, [manifest_stubs.entry(tmp_path, "trial")], runtime_processes={"trial": entry}
    )
    workspace = tmp_path / "trial"
    workspace.mkdir()
    args = ["status", "--project", str(tmp_path), "--json"]
    assert cli_main.run(args) == 1
    summary = json.loads(capsys.readouterr().out)[0]
    assert (summary["run_state"], summary["flow_state"]) == ("orphaned", "missing")
    command = shlex.split(summary["reconcile_cmd"])
    assert command[-2:] == ["--run-id", entry["run_id"]]
    assert cli_main.run(command[1:]) == 0
    capsys.readouterr()
    assert cli_main.run(args) == 1
    summary = json.loads(capsys.readouterr().out)[0]
    assert (summary["run_state"], summary["flow_state"]) == ("idle", "missing")
    assert not (workspace / "home/flow.json").exists()
    assert not json.loads((tmp_path / "project.json").read_text())["runtime_processes"]


def test_status_reports_steps_built_on_a_rerun_upstream_step(
    capsys, create_cli_project, create_flow_json
):
    project_dir = create_cli_project()
    run_dir = os.path.join(project_dir, "default")
    create_flow_json(
        run_dir,
        [
            {"name": name, "tool": tool, "state": "Success", "directory": directory}
            for name, tool, directory in (
                ("cts", "placeopt", "01_cts_placeopt"),
                ("routing", "placeopt", "02_routing_placeopt"),
                ("filler", "ecc", "03_filler_ecc"),
            )
        ],
    )
    root = Path(run_dir)
    answer(root, "01_cts_placeopt", "cts-1")
    answer(root, "02_routing_placeopt", "route-1", ("01_cts_placeopt", "cts-1"))
    answer(root, "03_filler_ecc", "filler-1", ("02_routing_placeopt", "route-1"))
    answer(root, "01_cts_placeopt", "cts-2")  # CTS reran on its own

    assert cli_main.run(["status", "--json", "--project", project_dir]) == 0
    records = json.loads(capsys.readouterr().out)

    assert records[0]["rerun_cmd"].startswith("ecc run --from routing")
    assert [
        (record["step"], record.get("stale_from")) for record in records if "step" in record
    ] == [("cts", None), ("routing", ["01_cts_placeopt"]), ("filler", ["02_routing_placeopt"])]

    assert cli_main.run(["status", "--project", project_dir]) == 0
    assert "stale from: 01_cts_placeopt" in capsys.readouterr().out


@pytest.mark.parametrize("command", [["status"], ["log", "synthesis"]])
def test_inspection_reports_toml_error_before_missing_workspace(tmp_path, capsys, command):
    (tmp_path / "ecc.toml").write_text("[design]\nname = @\n")
    rc = cli_main.run([*command, "--project", str(tmp_path), "--json"])
    error = json.loads(capsys.readouterr().out)[0]

    assert (rc, error["error"]) == (1, "config_error")
    assert error["reason"] == "invalid ecc.toml: Invalid value (at line 2, column 8)"
