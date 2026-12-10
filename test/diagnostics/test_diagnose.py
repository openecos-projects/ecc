import json

from chipcompiler.data.step.directories import recorded_step_directory
from chipcompiler.data.step.failure import checklist_gate_failure


def test_aggregate_and_bundle(project, tmp_path, set_flow, inspect_project):
    failure = checklist_gate_failure(
        {
            "name": "macro_placement",
            "checklist_status": {"failed_items": ["manual.macro.placement"]},
        },
        blocked_step="post_floorplan",
    )
    failure["evidence"] = [
        {"text": "wire private_bus;", "line": 31, "level": "error"},
        {"text": "Placement check failed.", "line": 32, "level": "error"},
    ]
    set_flow(
        ["synthesis", "macro_placement", "post_floorplan"],
        post_floorplan={"failure": failure},
        synthesis={
            "notices": [
                {"code": "syn.warning", "message": "Check constraints", "level": "warning"},
                {"code": "syn.info", "message": "Information", "level": "info"},
            ]
        },
    )
    (project / "source/home/checklist.json").write_text(
        json.dumps(
            {
                "items": [
                    {"id": "manual.macro.placement", "blocked": True, "step": "macro_placement"}
                ]
            }
        )
    )
    manifest = project / "project.json"
    value = json.loads(manifest.read_text())
    value["workspaces"].append({"workspace_id": "gone", "workspace_path": str(project / "gone")})
    manifest.write_text(json.dumps(value))
    workspace = project / "source"
    ledger = json.loads((workspace / "home/flow.json").read_text())
    directory = workspace / recorded_step_directory(ledger["steps"][0])
    directory.mkdir(exist_ok=True)
    (directory / "params.json").write_text(
        json.dumps(
            {
                "parameters": [
                    {"param": "threads", "value": 4, "default": 1, "source": "project"},
                    {
                        "param": "test.api_key",
                        "value": "private-key",
                        "default": "",
                        "source": "project",
                    },
                ]
            }
        )
    )
    bundle = tmp_path / "evidence.json"
    args = ("--workspace", "source", "--bundle", str(bundle))
    rc, report = inspect_project("diagnose", *args)
    assert inspect_project("diagnose", "run", *args) == (rc, report)
    assert report["root_cause"]["code"] == "macro.manual_placement_required"
    assert report["root_cause"]["blocked_steps"] == ["post_floorplan"]
    assert report["recovery_start_step"] == "macro_placement"
    assert [n["code"] for n in report["notices"]] == ["syn.warning"]
    codes = [d["code"] for d in report["diagnostics"]]
    assert "checklist.blocked" not in codes
    assert "project.missing-directory" in codes
    assert report["actions"][0]["id"] == "open_macro_editor"
    exported = json.loads(bundle.read_text())
    assert exported["plan"] and exported["versions"]
    assert exported["parameters"]["synthesis"][0]["value"] == 4
    assert exported["log_excerpts"]["post_floorplan"] == ["<redacted>", "Placement check failed."]
    assert all(secret not in bundle.read_text() for secret in ("private_bus", "private-key"))
    assert str(project) not in bundle.read_text()
    assert (project / "rtl/gcd.v").read_text().strip() not in bundle.read_text()


def test_older_gate_chain_and_bundle_evidence(project, tmp_path, set_flow, inspect_project):
    set_flow(
        ["macro_placement", "post_floorplan", "preplace"],
        macro_placement={
            "checklist_status": {"status": "blocked", "failed_items": ["manual.macro.placement"]}
        },
        post_floorplan={
            "checklist_status": {
                "status": "blocked",
                "failed_items": ["prerequisite:macro_placement"],
            }
        },
        preplace={
            "checklist_status": {
                "status": "blocked",
                "failed_items": ["prerequisite:post_floorplan"],
            },
            "resource_observation": {"peak_rss_bytes": 20480, "host_id": "private-host"},
        },
    )
    bundle = tmp_path / "report.json"
    _, report = inspect_project("diagnose", "--bundle", str(bundle))
    [gate] = [d for d in report["diagnostics"] if d["code"] == "macro.manual_placement_required"]
    assert gate["blocked_steps"] == ["post_floorplan", "preplace"]
    assert json.loads(bundle.read_text())["memory"]["preplace"] == {"peak_rss_bytes": 20480}


def test_diagnose_without_a_unique_workspace_reports_project_consistency(project, inspect_project):
    manifest = project / "project.json"
    value = json.loads(manifest.read_text())
    value["workspaces"].append({"workspace_id": "gone", "workspace_path": str(project / "gone")})
    manifest.write_text(json.dumps(value))
    rc, report = inspect_project("diagnose")
    assert rc == 0 and report["workspace"] is None
    assert any(d["code"] == "project.missing-directory" for d in report["diagnostics"])
