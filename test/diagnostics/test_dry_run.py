def test_create_plan_and_step_scoping(inspect_project):
    rc, report = inspect_project(
        "workspace", "create", "has space", "--dry-run", "--from", "synthesis", "--to", "synthesis"
    )
    assert rc == 0, report["diagnostics"]
    assert report["plan"] == {"steps": ["synthesis"], "kept_steps": [], "rerun_steps": []}
    rc, report = inspect_project("workspace", "create", "has space", "--dry-run")
    assert rc == 1
    assert report["plan"]["steps"] == [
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
    assert {d["code"] for d in report["diagnostics"]} == {"pdk-layermap"}


def test_create_conflict_and_pdk(project, inspect_project):
    rc, report = inspect_project("workspace", "create", "source", "--dry-run")
    assert rc == 1
    assert {d["code"] for d in report["diagnostics"]} >= {"workspace_registered", "run_exists"}
    config = project / "ecc.toml"
    config.write_text(config.read_text().replace('name = "ics55"', 'name = "unknown_pdk"'))
    rc, report = inspect_project("workspace", "create", "new", "--dry-run")
    assert rc == 1
    assert any("pdk" in d["summary"].lower() for d in report["diagnostics"])


def test_fork_range_and_conflict(set_flow, inspect_project):
    set_flow(["synthesis", "pre_floorplan"])
    rc, report = inspect_project(
        "workspace", "fork", "source", "branch", "--from", "pre_floorplan", "--dry-run"
    )
    assert rc == 0, report["diagnostics"]
    assert report["plan"] == {
        "steps": ["synthesis", "pre_floorplan"],
        "kept_steps": ["synthesis"],
        "rerun_steps": ["pre_floorplan"],
    }
    rc, report = inspect_project(
        "workspace", "fork", "source", "source", "--to", "unknown", "--dry-run"
    )
    assert rc == 1
    assert {d["code"] for d in report["diagnostics"]} >= {
        "workspace_id_conflict",
        "flow_step_not_found",
    }


def test_policy_additions_survive_range_and_preset(inspect_project):
    args = ["workspace", "create", "candidate", "--dry-run", "--insert", "lec@synthesis"]
    _, preset = inspect_project(*args, "--preset", "syn_sta", "--skip", "post_route_lec")
    _, bounded = inspect_project(*args, "--from", "synthesis", "--to", "synthesis")
    assert preset["plan"]["steps"][:2] == bounded["plan"]["steps"] == ["synthesis", "lec@synthesis"]


def test_pending_import_is_never_replayed(project, inspect_project):
    (project / ".ecc-import-journal.json").write_text("{}")
    rc, report = inspect_project("workspace", "create", "new", "--dry-run")
    assert rc == 1
    assert "recovery is pending" in str(report["diagnostics"])
