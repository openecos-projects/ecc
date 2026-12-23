import json

from typer.testing import CliRunner

from chipcompiler.cli.app import app
from chipcompiler.utility.workspace_lock import workspace_lock


def invoke(project, action, *flags, params=None):
    result = CliRunner().invoke(
        app,
        [
            "workspace",
            "repair",
            "source",
            "--project",
            str(project),
            "--action",
            action,
            "--json",
            "--params",
            json.dumps(params or {}),
            *flags,
        ],
        catch_exceptions=False,
    )
    return result.exit_code, json.loads(result.stdout)


def test_param_guard_and_verification(project, inspect_project):
    params = {"key": "place.target_density", "value": 0.55}
    code, plan = inspect_project(
        "workspace", "repair", "source", "--action", "set_param", "--params", json.dumps(params)
    )
    assert code == 0, plan
    assert plan["mode"] == "dry_run"
    assert plan["changes"] == [
        {
            "target": "place.target_density",
            "scope": "workspace",
            "step": "placement",
            "before": 0.4,
            "after": 0.55,
        }
    ]
    assert plan["invalidates_steps"][0] == "placement"
    assert "cts" in plan["invalidates_steps"]
    rc, stale = invoke(
        project, "set_param", "--apply", "--expected-fingerprint", "old", params=params
    )
    assert (rc, stale["error"]) == (1, "stale_repair_plan")
    assert [{k: v for k, v in d.items() if k != "occurrence_id"} for d in stale["diagnostics"]] == [
        {k: v for k, v in d.items() if k != "occurrence_id"} for d in plan["diagnostics"]
    ]
    path = project.parent / "plan.json"
    rc, applied = invoke(
        project,
        "set_param",
        "--apply",
        "--expected-fingerprint",
        plan["fingerprint"],
        "--report",
        str(path),
        params=params,
    )
    assert rc == 0, applied
    assert applied["status"] == "applied"
    assert json.loads(path.read_text()) == applied
    assert "remaining_blockers" in applied["verification"]
    assert invoke(project, "set_param", "--apply", params=params)[1]["status"] == "already_applied"


def test_candidate_preserves_source(project):
    source = project / "source"

    def files():
        return {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}

    original = files()
    rc, report = invoke(
        project,
        "fork_candidate",
        "--target-workspace",
        "trial",
        "--apply",
        params={"from_step": "placement", "place.target_density": 0.55},
    )
    assert rc == 0, report
    assert files() == original
    assert report["status"] == "applied"
    assert "0.55" in (project / "trial/home/params.toml").read_text()


def test_doctor_and_lock(project):
    manifest = project / "project.json"
    data = json.loads(manifest.read_text())
    data["workspaces"].append(
        {**data["workspaces"][0], "workspace_id": "gone", "workspace_path": str(project / "gone")}
    )
    manifest.write_text(json.dumps(data))
    with workspace_lock(project / "source"):
        assert invoke(project, "fix_project_doctor", "--apply")[0] == 20
    rc, report = invoke(project, "fix_project_doctor", "--apply")
    assert rc == 0, report
    assert report["verification"] == {
        "blocker_resolved": True,
        "remaining_blockers": 0,
        "diagnostics": [],
    }
    assert invoke(project, "fix_project_doctor", "--apply")[1]["status"] == "already_applied"


def test_rerun_and_refresh_preview(project, inspect_project):
    rc, plan = inspect_project(
        "workspace",
        "repair",
        "source",
        "--action",
        "rerun_step",
        "--params",
        '{"step":"placement"}',
    )
    assert rc == 0 and plan["command"].startswith("ecc run --only placement")
    (project / "rtl/gcd.v").write_text("module gcd; endmodule")
    rc, refresh = inspect_project("workspace", "repair", "source", "--action", "refresh_workspace")
    assert rc == 0 and any(change["target"] == "gcd.v" for change in refresh["changes"])


def test_reconcile_project_preview_and_apply(project):
    rc, plan = invoke(project, "reconcile_project")
    assert rc == 0 and any(c["target"] == "base_design" for c in plan["changes"])
    rc, applied = invoke(
        project, "reconcile_project", "--apply", "--expected-fingerprint", plan["fingerprint"]
    )
    assert rc == 0, applied
    assert applied["status"] == "applied"
    assert not applied["verification"]["remaining_blockers"]


def test_stale_state_after_intervening_edit(project):
    params = {"key": "place.target_density", "value": 0.53}
    rc, plan = invoke(project, "set_param", params=params)
    assert rc == 0
    assert invoke(project, "set_param", "--apply", params={**params, "value": 0.58})[0] == 0
    rc, rejection = invoke(
        project,
        "set_param",
        "--apply",
        "--expected-fingerprint",
        plan["fingerprint"],
        params=params,
    )
    assert (rc, rejection["error"]) == (1, "stale_repair_plan")
    assert rejection["fingerprint"] != plan["fingerprint"]
    assert invoke(project, "set_param", params=params)[1]["changes"][0]["before"] == 0.58


def test_repair_checks_native_support_calibration_and_flat_candidates(project):
    root = project / "source"
    original = (root / "home/params.toml").read_bytes()
    for key, value in (
        ("route.RT.-enable_timing", "1"),
        ("timing_opt.placement_wire_capacitance_pf_per_um", 0.001),
    ):
        rc, report = invoke(project, "set_param", params={"key": key, "value": value})
        assert (rc, report["status"]) == (1, "rejected")
        assert key in report["reason"]
        for patch in ({key: value}, {"params": {key: value}}):
            rc, report = invoke(
                project,
                "fork_candidate",
                "--target-workspace",
                "blocked",
                "--apply",
                params={"from_step": "timing_optimization", **patch},
            )
            assert (rc, report["status"]) == (1, "rejected")
            assert key in report["reason"]
    rc, report = invoke(
        project,
        "fork_candidate",
        "--target-workspace",
        "blocked",
        "--apply",
        params={
            "from_step": "timing_optimization",
            "params": {"timing_opt.hold_margin": 0.05},
            "route.RT.-enable_timing": "1",
        },
    )
    assert (rc, report["status"]) == (1, "rejected")
    assert "nested or flat" in report["reason"]
    assert not (project / "blocked").exists()
    assert (root / "home/params.toml").read_bytes() == original


def test_repair_respects_fixed_outline_and_keeps_manual_recovery(project):
    from chipcompiler.data.workspace.paths import workspace_config_paths

    floorplan = workspace_config_paths(project / "source")["floorplan"]
    config = json.loads(floorplan.read_text())
    config["die_builder"]["mode"] = "die_size"
    floorplan.write_text(json.dumps(config))
    for patch in ({"floorplan.core_util": 0.45}, {"params": {"floorplan.core_util": 0.45}}):
        rc, report = invoke(
            project,
            "fork_candidate",
            "--target-workspace",
            "blocked",
            params={"from_step": "pre_floorplan", **patch},
        )
        assert (rc, report["status"]) == (1, "rejected")
        assert "fixed or unknown outline" in report["reason"]
    rc, report = invoke(
        project,
        "fork_candidate",
        "--target-workspace",
        "trial",
        params={"from_step": "timing_optimization", "params": {"timing_opt.hold_margin": 0.05}},
    )
    assert rc == 0, report
    assert report["invalidates_steps"][0] == "timing_optimization"
