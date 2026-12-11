import json

import pytest

from chipcompiler.cli.command_handlers.signoff_check import _qor_gate
from chipcompiler.cli.experiments.operations import diagnose_workspace
from chipcompiler.cli.inspection.project_matrix import build_project_matrix
from chipcompiler.project.manifest import load_manifest
from test.cli.commands import test_report_project

matrix_project = test_report_project.matrix_project


@pytest.mark.parametrize(
    ("scenario", "score", "availability"),
    [
        ("current", 80.0, "available"),
        ("zero", 0.0, "available"),
        ("reset", None, "stale"),
        ("unrated", None, "not_rated"),
        ("foreign", None, "identity_mismatch"),
        ("invalid", None, "invalid"),
    ],
)
def test_workspace_commands_agree_on_current_qor(matrix_project, scenario, score, availability):
    project, add = matrix_project
    root, report = add("trial", None if scenario == "unrated" else 0 if scenario == "zero" else 80)
    home = root / "home"
    if scenario == "reset":
        flow_path = home / "flow.json"
        flow = json.loads(flow_path.read_text())
        for step in flow["steps"]:
            step["state"] = "Unstart"
        flow_path.write_text(json.dumps(flow))
    if scenario == "foreign":
        report["workspace"] = str(project / "other")
    if scenario == "invalid":
        del report["scoring_engine"]
        report["score"] = 80
    (home / "qor_report.json").write_text(json.dumps(report))
    (home / "checklist.json").write_text(json.dumps({"status": "ready", "checklist": []}))

    row = build_project_matrix(load_manifest(str(project)))["workspaces"][0]["qor"]
    diagnosis = diagnose_workspace(project, "trial")
    gate = _qor_gate(root)

    assert (row["score"], row["availability"]) == (score, availability)
    assert diagnosis["qor"] == {
        "available": score is not None,
        "score": score if score is not None else "unknown",
    }
    assert diagnosis["status"] == ("passed" if score is not None else "attention")
    assert gate["status"] == ("pass" if score is not None else "unknown")
    assert gate.get("stale", False) == (scenario == "reset")


def test_legacy_zero_keeps_command_specific_compatibility(matrix_project):
    project, add = matrix_project
    root, _ = add("trial", 0)
    (root / "home" / "qor_report.json").write_text('{"score": 0}')

    row = build_project_matrix(load_manifest(str(project)))["workspaces"][0]["qor"]

    assert (row["score"], row["availability"]) == (None, "invalid")
    assert diagnose_workspace(project, "trial")["qor"] == {"available": True, "score": 0.0}
    assert _qor_gate(root)["status"] == "pass"
