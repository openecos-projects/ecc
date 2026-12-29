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

    def _strip_occurrence_ids(obj):
        if isinstance(obj, dict):
            return {k: _strip_occurrence_ids(v) for k, v in obj.items() if k != "occurrence_id"}
        if isinstance(obj, list):
            return [_strip_occurrence_ids(item) for item in obj]
        return obj

    rc, report = inspect_project("diagnose", *args)
    rc_run, report_run = inspect_project("diagnose", "run", *args)
    assert (rc_run, _strip_occurrence_ids(report_run)) == (rc, _strip_occurrence_ids(report))
    assert report["root_cause"]["code"] == "macro.manual_placement_required"
    assert report["root_cause"]["blocked_steps"] == ["post_floorplan"]
    assert report["recovery_start_step"] == "macro_placement"
    assert [n["code"] for n in report["notices"]] == ["syn.warning"]
    codes = [d["code"] for d in report["diagnostics"]]
    assert "checklist.blocked" not in codes
    assert "project.missing-directory" in codes
    assert report["actions"][0]["id"] == "open_macro_editor"
    exported = json.loads(bundle.read_text())
    assert exported["bundle_mode"] == "ExportSafe"
    assert exported["plan"] and exported["versions"]
    assert exported["redaction_report"]["coverage"]["parameters"] == "keys_only"
    assert exported["redaction_report"]["coverage"]["raw_logs"] == "excluded"
    assert exported["parameters"]["synthesis"][0]["param"] == "threads"
    assert "value" not in exported["parameters"]["synthesis"][0]
    assert "log_excerpts" not in exported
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


def test_diagnose_retroactively_classifies_utilization_overflow(project, set_flow, inspect_project):
    (project / "source/home/params.toml").write_text("[params.core]\nutilitization = 0.78\n")
    set_flow(
        ["synthesis", "pre_floorplan", "timing_optimization"],
        timing_optimization={
            "state": "Incomplete",
            "failure": {
                "kind": "tool_error",
                "summary": (
                    "timing_optimization(sizer) worker reported failure: "
                    "RuntimeError: utilization 103.44% is larger than the 99.00% limit. "
                    "Please change the core size."
                ),
                "message": (
                    "timing_optimization(sizer) worker reported failure: "
                    "RuntimeError: utilization 103.44% is larger than the 99.00% limit. "
                    "Please change the core size."
                ),
                "evidence": [
                    {
                        "line": 12614,
                        "level": "error",
                        "text": (
                            "[ERROR DPL-0038] Utilization greater than 100%, impossible to legalize"
                        ),
                    }
                ],
            },
        },
    )
    _, report = inspect_project("diagnose", "--workspace", "source")
    root = report["root_cause"]
    assert root["code"] == "placement.area_or_density_infeasible"
    assert root["recovery_start_step"] == "pre_floorplan"
    assert root["facts"]["utilization_pct"] == 103.44
    assert root["facts"]["limit_pct"] == 99.0
    action = report["actions"][0]
    assert action["id"] == "fork_candidate"
    assert action["params"] == {"from_step": "pre_floorplan"}


def test_diagnose_surfaces_non_blocking_checklist_attention(project, set_flow, inspect_project):
    set_flow(["synthesis", "sta"], synthesis={"state": "Success"}, sta={"state": "Success"})
    (project / "source/home/checklist.json").write_text(
        json.dumps(
            {
                "status": "attention",
                "checklist": [
                    {
                        "id": "quality.sta.drv_clean",
                        "step": "sta",
                        "owner": "qor",
                        "policy": "warn",
                        "state": "failed",
                        "blocked": False,
                        "title": "STA max transition / capacitance / fanout",
                        "summary": "sta_max_capacitance_violation_count=1 (required == 0)",
                    }
                ],
            }
        )
    )
    _, report = inspect_project("diagnose", "--workspace", "source")
    warnings = [d for d in report["diagnostics"] if d["code"] == "checklist.attention"]
    assert len(warnings) == 1
    assert warnings[0]["severity"] == "warning"
    assert warnings[0]["cause_step"] == "sta"
    assert "sta_max_capacitance_violation_count=1" in warnings[0]["summary"]
