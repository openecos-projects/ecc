import json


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
    assert {d["code"] for d in report["diagnostics"]} == {"pdk-layermap", "config-emir"}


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


def test_create_checks_synthesis_entry_inputs(project, inspect_project):
    config = project / "ecc.toml"
    config.write_text(config.read_text().replace('rtl = ["rtl/gcd.v"]', "rtl = []"))
    rc, report = inspect_project(
        "workspace", "create", "new", "--dry-run", "--from", "synthesis", "--to", "synthesis"
    )
    assert (rc, report["ready"]) == (1, False)
    assert [d["summary"] for d in report["diagnostics"]] == [
        "step_input_missing: synthesis requires design.rtl"
    ]


def test_create_checks_emir_for_the_selected_plan_and_overrides(project, inspect_project):
    layer_map = project.parent / "pdk/techfile/icsprout55.layermap"
    layer_map.parent.mkdir(exist_ok=True)
    layer_map.touch()
    command = ["workspace", "create", "new", "--dry-run"]
    rc, report = inspect_project(*command)
    assert (rc, report["ready"]) == (1, False)
    (issue,) = [d for d in report["diagnostics"] if d["code"] == "config-emir"]
    assert issue["cause_step"] == "emir"
    assert "ecc param set emir.technology_file_path" in issue["summary"]

    technology = project / "process.tech"
    technology.touch()
    for args in (["--skip", "emir"], ["--set", f"emir.technology_file_path={technology}"]):
        rc, report = inspect_project(*command, *args)
        assert (rc, report["ready"], report["diagnostics"]) == (0, True, [])


def test_emir_preflight_uses_effective_project_technology(project, inspect_project):
    pdk = project.parent / "pdk"
    layer_map = pdk / "techfile/icsprout55.layermap"
    layer_map.parent.mkdir(exist_ok=True)
    layer_map.touch()
    technology = pdk / "process.tech"
    technology.touch()
    override = pdk / "ecc-configs/ecc/emir_ecc.json"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text(json.dumps({"technology_file_path": str(technology)}))
    create = ["workspace", "create", "new", "--dry-run"]

    def ready(*extra):
        rc, report = inspect_project(*create, *extra)
        assert (rc, report["ready"], report["diagnostics"]) == (0, True, [])

    rc, records = inspect_project("check")
    assert rc == 0, records
    assert not any(r.get("warning") == "emir_technology_missing" for r in records)
    ready()

    config = project / "ecc.toml"
    original = config.read_text()
    stale = f'\n[params.emir]\ntechnology_file_path = "{project / "missing.tech"}"\n'
    config.write_text(original + stale)
    rc, report = inspect_project(*create)
    assert (rc, [d["code"] for d in report["diagnostics"]]) == (1, ["config-emir"])
    ready("--set", f"emir.technology_file_path={technology}")
    config.write_text(original + 'skip_steps = ["emir"]\n' + stale)
    ready()
    rc, report = inspect_project(*create, "--set", "emir.technology_file_path=missing.tech")
    assert rc == 1 and any(d["code"] == "invalid_parameter" for d in report["diagnostics"])
