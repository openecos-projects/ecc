import json

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.experiments.candidate_evidence import normalized_step_statuses


@pytest.mark.parametrize("command", [["status"], ["report", "step"], ["report", "project"]])
def test_legacy_reset_verdicts_are_ignored_but_gates_survive(
    tmp_path, manifest_stubs, create_flow_json, capsys, command
):
    manifest_stubs.write(tmp_path, [manifest_stubs.entry(tmp_path, "baseline")])
    workspace = tmp_path / "baseline"
    steps = [
        ("synthesis", "Unstart", "passed"),
        ("pre_floorplan", "Unstart", "attention"),
        ("macro_placement", "Unstart", "blocked"),
        ("placement", "Success", "passed"),
    ]
    create_flow_json(
        workspace,
        [
            {
                "name": name,
                "tool": "ecc",
                "state": state,
                "checklist_status": {
                    "status": verdict,
                    "blocked": verdict == "blocked",
                    "failed_items": ["prerequisite:synthesis"] if verdict == "blocked" else [],
                },
            }
            for name, state, verdict in steps
        ],
    )
    path = workspace / "home/flow.json"
    original = path.read_bytes()
    assert cli_main.run([*command, "--project", str(tmp_path), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    if command == ["report", "project"]:
        rows = rows[0]["workspaces"][0]["steps"]
    else:
        rows = [row for row in rows if "step" in row]
    assert [row.get("checklist_status") for row in rows] == [None, None, "blocked", "passed"]
    assert rows[2]["checklist_blocked"] is True
    assert rows[2]["checklist_failed_items"] == ["prerequisite:synthesis"]
    assert path.read_bytes() == original


def test_sweep_ignores_legacy_verdict_in_flow_and_status_fallback():
    step = {"name": "synthesis", "state": "Unstart", "checklist_status": {"status": "passed"}}
    status = {"step": "synthesis", "status": "unstart", "checklist_status": "passed"}
    expected = [{"name": "synthesis", "status": "unstart", "checklist": "unknown"}]
    assert normalized_step_statuses({"steps": [step]}, []) == expected
    assert normalized_step_statuses({}, [status]) == expected

    legacy = {"name": "synthesis", "state": "Unstart", "checklist": [{"blocked": True}]}
    assert normalized_step_statuses({"steps": [legacy]}, [])[0]["checklist"] == "blocked"
