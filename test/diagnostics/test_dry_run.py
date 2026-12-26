def test_create_plan_and_step_scoping(inspect_project, monkeypatch):
    from chipcompiler.data import SkippableStepEnum, StepEnum, ToolName
    from chipcompiler.rtl2gds import builder as rtl2gds_builder

    rc, report = inspect_project(
        "workspace", "create", "has space", "--dry-run", "--from", "synthesis", "--to", "synthesis"
    )
    assert rc == 0, report["diagnostics"]
    assert report["plan"] == {"steps": ["synthesis"], "kept_steps": [], "rerun_steps": []}
    # Default placeopt flow does not trigger the Sizer-only whitespace restriction.
    _, report = inspect_project("workspace", "create", "has space", "--dry-run")
    assert not any(d["code"] == "workspace_path_whitespace" for d in report["diagnostics"])
    # Legacy Sizer flows still reject whitespace workspace paths in dry-run preflight.
    sizer_chain = tuple(
        (step, ToolName.SIZER.value)
        if step in {StepEnum.PREPLACE, SkippableStepEnum.TIMING_OPT}
        else (step, tool)
        for step, tool in rtl2gds_builder._RTL2GDS_CHAIN
    )
    monkeypatch.setattr(rtl2gds_builder, "_RTL2GDS_CHAIN", sizer_chain)
    rc, report = inspect_project("workspace", "create", "has space", "--dry-run")
    assert rc == 1
    assert any(d["code"] == "workspace_path_whitespace" for d in report["diagnostics"])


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
    _, preset = inspect_project(*args, "--preset", "syn_sta", "--skip", "timing_optimization")
    _, bounded = inspect_project(*args, "--from", "synthesis", "--to", "synthesis")
    assert preset["plan"]["steps"][:2] == bounded["plan"]["steps"] == ["synthesis", "lec@synthesis"]


def test_pending_import_is_never_replayed(project, inspect_project):
    (project / ".ecc-import-journal.json").write_text("{}")
    rc, report = inspect_project("workspace", "create", "new", "--dry-run")
    assert rc == 1
    assert "recovery is pending" in str(report["diagnostics"])
